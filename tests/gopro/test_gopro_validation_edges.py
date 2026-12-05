"""Граничные проверки валидации GoPro: история, опции, ошибки, origin и адаптер."""

from __future__ import annotations

import io
import json
import ssl
from collections.abc import Mapping
from http import HTTPStatus
from pathlib import Path
from typing import cast
from urllib.request import OpenerDirector

import pytest
import yaml

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.backend_adapter import backend_entry_error
from core.gopro_codec_history import GoProRequestError, convert_messages
from core.gopro_codec_options import build_gopro_request
from core.gopro_credentials import GoProCredentials
from core.gopro_errors import (
    map_transport_failure,
    map_upstream_status,
)
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_session import derive_session
from core.gopro_sse import GoProStreamTranscoder
from core.gopro_token_manager import GigaChatTokenManager, GoProTokenError
from core.gopro_transport import GoProTransport, build_outbound_headers
from core.gopro_usage import normalize_gopro_usage
from core.url_origin_policy import AllowlistPolicyError, parse_allow_entries


def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


@pytest.fixture
def limits() -> GoProLimits:
    """Читает эксплуатационные параметры из проектных SSOT."""
    root = Path(__file__).resolve().parents[2]
    defaults = _mapping(
        cast("object", json.loads((root / "adapters/gigachat_gopro_defaults.json").read_text("utf-8")))
    )
    manifest = _mapping(
        cast("object", yaml.safe_load((root / "providers.d/gigachat-corp.yaml").read_text("utf-8")))
    )
    bridge = _mapping(_mapping(manifest["transport"])["bridge"])
    return load_gopro_limits({**defaults, **bridge})


def test_history_validation_edges() -> None:
    """Невалидный тип/пустота истории и не-function tool_calls дают 400; пустые args -> {}."""
    for bad in ("not-a-list", [], [{"role": "assistant", "tool_calls": [{"type": "other", "id": "c1", "function": {"name": "f", "arguments": "{}"}}]}]):
        with pytest.raises(GoProRequestError) as caught:
            _ = convert_messages(bad)
        assert caught.value.status == HTTPStatus.BAD_REQUEST
    converted = convert_messages([
        {
            "role": "assistant",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": ""}}],
        }
    ])
    block = _mapping(cast("list[object]", converted[int()]["content"])[int()])
    assert _mapping(block["function_call"])["arguments"] == {}


def test_options_validation_edges(limits: GoProLimits) -> None:
    """Нечисловые/неконечные опции сэмплинга, tool_choice и tools валидируются 400."""
    base_msgs: list[object] = [{"role": "user", "content": "hi"}]
    for extra in (
        {"temperature": True},
        {"temperature": "warm"},
        {"temperature": float("nan")},
        {"tool_choice": "required"},
        {"tools": "not-a-list"},
        {"tool_choice": "invalid"},
        {"tool_choice": {"function": {"name": "lookup"}}},
    ):
        with pytest.raises(GoProRequestError) as caught:
            _ = build_gopro_request(
                {"messages": base_msgs, **extra},
                "GigaChat-4-708B-A41B",
                limits.default_max_tokens,
                limits,
                safe_input_tokens=limits.default_safe_input_tokens,
            )
        assert caught.value.status == HTTPStatus.BAD_REQUEST
    none_req = _mapping(
        cast(
            "object",
            json.loads(
                build_gopro_request(
                    {
                        "messages": base_msgs,
                        "tool_choice": "none",
                        "tools": [{"type": "function", "function": {"name": "f"}}],
                    },
                    "GigaChat-4-708B-A41B",
                    limits.default_max_tokens,
                    limits,
                    safe_input_tokens=limits.default_safe_input_tokens,
                )
            ),
        )
    )
    assert "tools" not in none_req and "tool_config" not in none_req


@pytest.mark.parametrize("choice, expected", [
    ("auto", {"mode": "auto"}),
    ("required", {"mode": "forced"}),
    ({"type": "function", "function": {"name": "lookup"}}, {"mode": "forced", "function_name": "lookup"}),
    ({"function": {"name": "lookup"}}, {"mode": "forced", "function_name": "lookup"}),
])
def test_tool_choice_policy(limits: GoProLimits, choice: object, expected: object) -> None:
    """Выбор инструмента преобразуется в политику GoPro v2."""
    body: dict[str, object] = {"messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "lookup"}}], "tool_choice": choice}
    raw = build_gopro_request(body, "m", limits.default_max_tokens, limits,
                             safe_input_tokens=limits.default_safe_input_tokens)
    assert _mapping(cast("object", json.loads(raw)))["tool_config"] == expected


@pytest.mark.parametrize("choice", [False, "bad", {}, {"type": "other"}, {"function": {"name": ""}}])
def test_invalid_choice_with_tools(limits: GoProLimits, choice: object) -> None:
    """Наличие инструментов не скрывает ошибку выбора."""
    with pytest.raises(GoProRequestError) as caught:
        _ = build_gopro_request({"messages": [{"role": "user", "content": "hi"}],
            "tools": [{"name": "lookup"}], "tool_choice": choice}, "m",
            limits.default_max_tokens, limits, safe_input_tokens=limits.default_safe_input_tokens)
    assert caught.value.status == HTTPStatus.BAD_REQUEST


def test_multiple_history_calls() -> None:
    """Два вызова остаются одним ходом, результаты связаны по идентификаторам."""
    calls = [{"id": name, "function": {"name": name, "arguments": "{}"}} for name in ("lookup", "search")]
    messages: list[object] = [{"role": "assistant", "content": "Проверяю", "tool_calls": calls}]
    messages.extend({"role": "tool", "tool_call_id": name, "content": "ok"} for name in ("lookup", "search"))
    assert convert_messages(messages) == [
        {"role": "assistant", "content": [{"type": "text", "text": "Проверяю"},
            {"function_call": {"id": "lookup", "name": "lookup", "arguments": {}}},
            {"function_call": {"id": "search", "name": "search", "arguments": {}}}]},
        {"role": "tool", "content": [{"function_result": {"id": "lookup", "name": "lookup", "result": '"ok"'}}]},
        {"role": "tool", "content": [{"function_result": {"id": "search", "name": "search", "result": '"ok"'}}]},
    ]


def test_parallel_calls_of_same_function_keep_distinct_ids() -> None:
    """Параллельные вызовы одной функции различаются по tool_call_id."""
    messages: list[object] = [
        {
            "role": "assistant",
            "content": "Проверяю",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "lookup", "arguments": "{}"}},
                {"id": "call_2", "function": {"name": "lookup", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "first"},
        {"role": "tool", "tool_call_id": "call_2", "content": "second"},
    ]
    assert convert_messages(messages) == [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Проверяю"},
                {"function_call": {"id": "call_1", "name": "lookup", "arguments": {}}},
                {"function_call": {"id": "call_2", "name": "lookup", "arguments": {}}},
            ],
        },
        {
            "role": "tool",
            "content": [
                {"function_result": {"id": "call_1", "name": "lookup", "result": '"first"'}}
            ],
        },
        {
            "role": "tool",
            "content": [
                {"function_result": {"id": "call_2", "name": "lookup", "result": '"second"'}}
            ],
        },
    ]


def test_unprocessable_entity_is_not_retried_or_failed_over() -> None:
    """HTTP 422 возвращается клиенту без retry/failover и сохраняет причину."""
    detail = "Function calls count does not match function results count"
    mapping = map_upstream_status(int(HTTPStatus.UNPROCESSABLE_ENTITY), detail=detail)
    assert mapping.status_code == int(HTTPStatus.UNPROCESSABLE_ENTITY)
    assert mapping.code == "invalid_request_error"
    assert mapping.retryable is False
    assert mapping.failover is False
    assert detail in mapping.message


def test_error_mapping_and_transport_failures() -> None:
    """Маппинг HTTP-статусов и транспортных исключений сохраняет коды и retryable."""
    assert map_upstream_status(int(HTTPStatus.BAD_REQUEST), detail="bad").status_code == 400
    assert map_upstream_status(int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)).status_code == 413
    assert map_upstream_status(int(HTTPStatus.UNAUTHORIZED)).code == "upstream_auth_failed"
    assert map_upstream_status(int(HTTPStatus.TOO_MANY_REQUESTS), retry_after_s=2.0).retry_after_s == 2.0
    assert map_upstream_status(int(HTTPStatus.GATEWAY_TIMEOUT)).status_code == 504
    timeout_map = map_transport_failure(TimeoutError("Bearer secret-tok"))
    assert timeout_map.status_code == 504 and timeout_map.retryable is True and "secret-tok" not in timeout_map.message
    tls_map = map_transport_failure(ssl.SSLError("cert failed"))
    assert tls_map.code == "upstream_tls_error" and tls_map.retryable is False
    net_map = map_transport_failure(OSError("reset"))
    assert net_map.code == "upstream_transport_error" and net_map.retryable is True


def test_usage_empty_and_partial() -> None:
    """Пустой usage даёт None; частичные input/output нормализуются без сбоев."""
    assert normalize_gopro_usage({}) is None
    assert normalize_gopro_usage({"input_tokens": 5}) == {
        "prompt_tokens": 5,
        "completion_tokens": 0,
        "total_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 0},
    }
    assert normalize_gopro_usage({"output_tokens": 3}) == {
        "prompt_tokens": 0,
        "completion_tokens": 3,
        "total_tokens": 3,
        "prompt_tokens_details": {"cached_tokens": 0},
    }


def test_sse_metadata_and_invalid_payload() -> None:
    """SSE сохраняет upstream id/created и шлёт error-кадр на не-объектном JSON."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41")
    frames = codec.feed(
        b'event: response.message.delta\ndata: {"id":"up-1","created":1700000000,"delta":{"content":"ok"}}\n\n'
    )
    payload = _mapping(cast("object", json.loads(frames[0].removeprefix("data: ").strip())))
    assert payload["id"] == "up-1" and payload["created"] == 1700000000
    err_frames = codec.feed(b'event: response.message.delta\ndata: ["not-an-object"]\n\n')
    assert len(err_frames) == 1 and "upstream_invalid_response" in err_frames[0]


def test_url_origin_policy_and_backend_validation() -> None:
    """Некорректные port/path_prefix и нестроковый base_url отклоняются fail-closed."""
    for bad_entry in (
        [{"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 0, "path_prefix": "/"}],
        [{"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "v2"}],
    ):
        with pytest.raises(AllowlistPolicyError):
            _ = parse_allow_entries(bad_entry, remote_https_allowed=True, env_remote_enabled=True)
    err = backend_entry_error(
        "gigachat-corp",
        {"kind": "gigachat_gopro", "base_url": 12345},
        {"gigachat_gopro": GigaChatGoProAdapter},
        constraints_enabled=True,
    )
    assert err != ""


def test_transport_and_adapter_validation(limits: GoProLimits) -> None:
    """Транспорт и адаптер отклоняют неверный origin, idle_timeout и CRLF в заголовках."""
    creds = GoProCredentials("prod", "https://gigachat.sberdevices.ru", "u", "k")
    allow: list[Mapping[str, object]] = [
        {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
    ]
    for bad_idle in (0.0, limits.safety_cap_s + 1.0):
        with pytest.raises(ValueError, match="gopro_idle_timeout_invalid"):
            _ = GoProTransport(creds, limits, allow, max_concurrent=1, idle_timeout_s=bad_idle)
    for bad_hdr in ("ok\r\nEvil: 1", "bad\nval"):
        with pytest.raises(ValueError, match="gopro_header_invalid"):
            _ = build_outbound_headers("Bearer tok", limits, request_id=bad_hdr)
    bad_creds = GoProCredentials("prod", "http://gigachat.sberdevices.ru", "u", "k")
    with pytest.raises(ValueError, match="gopro_origin_denied"):
        _ = GoProTransport(bad_creds, limits, allow, max_concurrent=1, idle_timeout_s=limits.token_timeout_s)
    for bad_cfg in (
        {"base_url": "https://gigachat.sberdevices.ru/v2", "idle_timeout_s": limits.token_timeout_s, "max_concurrent": 1, "allow_base_url": allow},
        {"base_url": "https://evil.example.com", "idle_timeout_s": limits.token_timeout_s, "max_concurrent": 1, "allow_base_url": allow},
        {"base_url": "https://gigachat.sberdevices.ru", "idle_timeout_s": False, "max_concurrent": 1, "allow_base_url": allow},
    ):
        with pytest.raises(ValueError):
            _ = GigaChatGoProAdapter("bad", bad_cfg, lambda: {"models": {}})


def test_session_attestation_omitted_allowed(limits: GoProLimits) -> None:
    """Zero-Canon без поля attested в теле разрешён на аттестованном маршруте."""
    res = derive_session({}, {"messages": [{"role": "user", "content": "q"}]}, "m", limits, zero_canon=True, attested=True)
    assert res.session_class == "zc" and res.session_id.startswith("bridge-zc-")


@pytest.mark.parametrize("payload", [{"tok": "t"}, {"tok": "t", "exp": True}])
def test_token_manager_rejects_missing_or_bool_exp(
    limits: GoProLimits, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    """Токен без числового exp отклоняется GoProTokenError."""
    raw = json.dumps(payload).encode("utf-8")

    class _FakeResp(io.BytesIO):
        status: int = 200

    def _fake_open(_self: OpenerDirector, _req: object, timeout: float = 0.0) -> _FakeResp:
        _ = timeout
        return _FakeResp(raw)

    monkeypatch.setattr(OpenerDirector, "open", _fake_open)
    creds = GoProCredentials("prod", "https://gigachat.sberdevices.ru", "u", "k")
    mgr = GigaChatTokenManager(creds, limits)
    with pytest.raises(GoProTokenError, match="gopro_token_missing_exp"):
        _ = mgr.get_token()
