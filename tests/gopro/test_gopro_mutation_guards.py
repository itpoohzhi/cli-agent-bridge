"""Целевые edge-case тесты для критических веток GoPro и Zero-Canon."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast
from urllib.request import OpenerDirector

import pytest
import yaml

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.backend_adapter import backend_entry_error
from core.gopro_codec_history import GoProRequestError, convert_messages
from core.gopro_codec_options import build_gopro_request
from core.gopro_codec_response import StreamResponseAggregator, build_nonstream_completion
from core.gopro_credentials import GoProCredentials
from core.gopro_errors import GoProUpstreamError
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_session import GoProSessionError, derive_session
from core.gopro_token_manager import GigaChatTokenManager, GoProTokenError
from core.gopro_transport import GoProTransport
from core.gopro_usage import normalize_gopro_usage
from core.url_origin_policy import (
    AllowlistPolicyError,
    base_url_allowed,
    host_matches_allowlist,
    parse_allow_entries,
)
from core.zero_canon_http import filter_zero_canon_providers

_HOST = "https://gigachat.sberdevices.ru"
_MODEL = "GigaChat-4-708B-A41B"
_ALLOW: list[Mapping[str, object]] = [
    {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
]


def _map(val: object) -> Mapping[str, object]:
    assert isinstance(val, Mapping)
    return cast("Mapping[str, object]", val)


class _Sink:
    def __init__(self) -> None:
        self.accepts_presend_errors: bool = False
        self.status: int = 0
        self.body: bytearray = bytearray()

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        del headers
        self.status = status

    def write(self, data: bytes) -> None:
        self.body.extend(data)

    def client_gone(self) -> bool:
        return False


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, hdrs: dict[str, str] | None = None) -> None:
        super().__init__(data)
        self.status: int = 200
        self._hdrs: dict[str, str] = hdrs or {}

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._hdrs.get(name, default)


class _Tok:
    def get_token(self) -> str:
        return "tok-ok"

    def invalidate_if_matches(self, token: str) -> bool:
        return bool(token)


@pytest.fixture
def limits() -> GoProLimits:
    root = Path(__file__).resolve().parents[2]
    d = _map(cast("object", json.loads((root / "adapters/gigachat_gopro_defaults.json").read_text("utf-8"))))
    m = _map(cast("object", yaml.safe_load((root / "providers.d/gigachat-corp.yaml").read_text("utf-8"))))
    return load_gopro_limits({**d, **_map(_map(m["transport"])["bridge"])})


def test_usage_none_bool_and_second_nested_dict() -> None:
    """normalize_gopro_usage: None -> None, bool отсеивается, второй вложенный словарь читается."""
    assert normalize_gopro_usage(None) is None
    assert normalize_gopro_usage("bad") is None
    res = normalize_gopro_usage({
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "prompt_tokens_details": {"other": 1},
        "input_tokens_details": {"cached_tokens": 4},
    })
    assert res is not None and res["prompt_tokens_details"] == {"cached_tokens": 4}
    res_bool = normalize_gopro_usage({"prompt_tokens": True, "completion_tokens": 5})
    assert res_bool is not None and res_bool["prompt_tokens"] == 0 and res_bool["total_tokens"] == 5


def test_transport_rejects_userinfo_and_query_on_allowed_host(limits: GoProLimits) -> None:
    """Транспорт отклоняет userinfo и query даже на разрешённом host."""
    for bad in ("https://u:p@gigachat.sberdevices.ru", "https://gigachat.sberdevices.ru?x=1"):
        creds = GoProCredentials("prod", bad, "u", "k")
        with pytest.raises(ValueError, match="gopro_origin_denied"):
            _ = GoProTransport(creds, limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s)


def test_codec_response_tool_args_and_bool_int_guard(limits: GoProLimits) -> None:
    """Агрегатор сериализует arguments=None в пустую строку и отвергает bool в int-полях."""
    agg = StreamResponseAggregator("m", limits=limits)
    agg.feed({
        "created": True,
        "choices": [{
            "delta": {
                "tool_calls": [
                    {"index": True, "id": "c1", "function": {"name": "fn", "arguments": None}},
                    {"index": 1, "id": "c2", "function": {"name": "fn2", "arguments": {"k": 1}}},
                ]
            }
        }],
    })
    agg.feed({"choices": [{"finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
    out = agg.finish()
    assert out["created"] == 0
    choices = cast("list[dict[str, object]]", out["choices"])
    msg = cast("dict[str, object]", choices[0]["message"])
    tcs = cast("list[dict[str, object]]", msg["tool_calls"])
    assert cast("dict[str, object]", tcs[0]["function"])["arguments"] == ""
    assert cast("dict[str, object]", tcs[1]["function"])["arguments"] == '{"k": 1}'
    non = build_nonstream_completion(
        {"choices": [{"message": {"content": "ok", "tool_calls": [{"id": "x", "function": {"name": "f", "arguments": None}}]}}]},
        "m",
    )
    n_msg = cast("dict[str, object]", cast("list[dict[str, object]]", non["choices"])[0]["message"])
    assert cast("dict[str, object]", cast("list[dict[str, object]]", n_msg["tool_calls"])[0]["function"])["arguments"] == ""


def test_codec_options_tool_description_empty_omitted(limits: GoProLimits) -> None:
    """Пустой или нестроковый description у function-инструмента не попадает в GoPro payload."""
    raw = build_gopro_request(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "function", "function": {"name": "f_empty", "description": ""}},
                {"type": "function", "function": {"name": "f_desc", "description": "desc"}},
            ],
        },
        upstream_model=_MODEL,
        catalog_max_tokens=limits.default_max_tokens,
        safe_input_tokens=limits.default_safe_input_tokens,
        limits=limits,
    )
    payload = _map(cast("object", json.loads(raw.decode("utf-8"))))
    funcs = cast("list[dict[str, object]]", _map(_map(cast("list[object]", payload["tools"])[int()])["functions"])["specifications"])
    assert "description" not in funcs[0] and funcs[1]["description"] == "desc"


def test_origin_policy_session_and_zero_canon_origin_edges(limits: GoProLimits) -> None:
    """Политика URL, пустые messages в derive_session и Zero-Canon origin gate."""
    assert base_url_allowed("unknown", "http://127.0.0.1:9000/v1") is False
    assert base_url_allowed("passthrough", "") is False
    assert base_url_allowed("gigachat_gopro", _HOST, remote_https_allowed=True) is True
    assert host_matches_allowlist(_HOST, _ALLOW) is True
    assert host_matches_allowlist("https://other.example.com", _ALLOW) is False
    empty_s = derive_session({}, {"messages": []}, _MODEL, limits, zero_canon=False)
    user_s = derive_session({}, {"messages": [{"role": "user", "content": "x"}]}, _MODEL, limits, zero_canon=False)
    sys_s = derive_session({}, {"messages": [{"role": "system", "content": "s"}]}, _MODEL, limits, zero_canon=False)
    zc_s = derive_session({}, {"messages": []}, _MODEL, limits, zero_canon=True, attested=True)
    assert empty_s.session_class == "pfx" and empty_s.session_id != user_s.session_id
    assert empty_s.session_id != sys_s.session_id and zc_s.session_class == "zc"
    kept = filter_zero_canon_providers(
        ["ok-gp", "bad-gp"],
        provider_configs={
            "ok-gp": {"kind": "gigachat_gopro", "base_url": _HOST, "zero_canon_attested": True},
            "bad-gp": {"kind": "gigachat_gopro", "base_url": "http://gigachat.sberdevices.ru", "zero_canon_attested": True},
        },
    )
    assert kept == ["ok-gp"]


def test_adapter_origin_path_and_include_usage_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Адаптер отклоняет path в base_url и управляет usage в stream/nonstream."""
    bad_cfg: dict[str, object] = {
        "base_url": _HOST + "/v2", "idle_timeout_s": limits.token_timeout_s,
        "safety_cap_s": limits.safety_cap_s, "max_concurrent": 1, "allow_base_url": _ALLOW,
    }
    with pytest.raises(ValueError, match="gopro_origin_denied"):
        _ = GigaChatGoProAdapter("custom-gp", bad_cfg, lambda: {})
    env_file = tmp_path / "corp.env"
    env_file.write_text(f"GIGACHAT_CORP_PROD_URL={_HOST}\nGIGACHAT_CORP_USER=u\nGIGACHAT_CORP_PROD_PASS=p\n", "utf-8")
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    cat = lambda: {"models": {"m": {"backend": "gigachat-corp", "upstream_model": _MODEL}}}  # noqa: E731
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, cat)
    sse = (
        b'event: response.message.delta\ndata: {"delta":{"content":"ok"}}\n\n'
        b'event: response.completed\ndata: {"finish_reason":"stop","usage":{"prompt_tokens":7,"completion_tokens":3}}\n\n'
    )

    class _Tr:
        def open(self, *_a: object, **_k: object) -> _Resp:
            return _Resp(sse)

        def chunks(self, _r: object) -> list[bytes]:
            return [sse]

    monkeypatch.setattr(adapter, "_get_transport", lambda: _Tr())
    s_non, s_yes, s_no = _Sink(), _Sink(), _Sink()
    msg = [{"role": "user", "content": "hi"}]
    adapter.handle(request={"model": "m", "stream": False, "messages": msg}, headers={}, sink=s_non)
    adapter.handle(request={"model": "m", "stream": True, "stream_options": {"include_usage": True}, "messages": msg}, headers={}, sink=s_yes)
    adapter.handle(request={"model": "m", "stream": True, "stream_options": {"include_usage": False}, "messages": msg}, headers={}, sink=s_no)
    assert "usage" in _map(cast("object", json.loads(s_non.body.decode("utf-8"))))
    assert b'"usage"' in s_yes.body and b'"usage"' not in s_no.body


def test_transport_request_id_echo_warning_and_legacy_backend_entry(
    limits: GoProLimits, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """X-Request-ID echo логирует warning только при расхождении; legacy backend_entry_error."""
    tok_mgr = cast("GigaChatTokenManager", cast("object", _Tok()))
    tr = GoProTransport(GoProCredentials("prod", _HOST, "u", "k"), limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s, token_manager=tok_mgr)
    resps = [_Resp(b"ok", {"X-Request-ID": "r1"}), _Resp(b"ok", {"X-Request-ID": "diff"})]
    monkeypatch.setattr(OpenerDirector, "open", lambda _s, _r, timeout=0.0: resps.pop(0))
    with caplog.at_level(logging.WARNING, logger="core.gopro_transport"):
        with tr.open(limits.chat_path, b"{}", request_id="r1", session_id="s1"):
            pass
        assert "gopro_request_id_echo_mismatch" not in caplog.text
        with tr.open(limits.chat_path, b"{}", request_id="r1", session_id="s1"):
            pass
        assert "gopro_request_id_echo_mismatch" in caplog.text
    kinds: dict[str, object] = {"gigachat_gopro": GigaChatGoProAdapter}
    assert backend_entry_error("gp", {"kind": "gigachat_gopro", "base_url": "http://evil.example.com"}, kinds, constraints_enabled=False) == "backend_base_url_invalid"
    assert backend_entry_error("gp", {"kind": "gigachat_gopro", "base_url": 123}, kinds, constraints_enabled=False) == "backend_base_url_invalid"
    assert backend_entry_error("gp", {"kind": "gigachat_gopro", "base_url": _HOST}, kinds, constraints_enabled=False) == ""


def test_codec_history_allowlist_and_non_first_user_anchor(limits: GoProLimits) -> None:
    """История отклоняет пустые роли/не-текст, allowlist схемы/порты, якорь first_non_system."""
    for bad_msgs in (
        [{"role": "", "content": "hi"}],
        [{"role": "user", "content": [{"type": "image_url", "url": "x"}]}],
        [{"role": "user", "content": [{"type": "text", "text": ""}]}],
    ):
        with pytest.raises(GoProRequestError):
            _ = convert_messages(bad_msgs)
    for bad_allow in (
        [{"scheme": "ftp", "host": "x", "port": 443}],
        [{"scheme": "https", "host": "", "port": 443}],
        [{"scheme": "https", "host": "x", "port": True}],
        [{"scheme": "https", "host": "x", "port": 443, "path_prefix": "no-slash"}],
        "not-a-list",
    ):
        with pytest.raises(AllowlistPolicyError):
            _ = parse_allow_entries(bad_allow, remote_https_allowed=True, env_remote_enabled=False)
    with pytest.raises(AllowlistPolicyError) as err:
        _ = parse_allow_entries([{"scheme": "http", "host": "remote.example.com", "port": 80}], remote_https_allowed=False, env_remote_enabled=False)
    assert "provider_allowlist_remote_forbidden" in err.value.slugs and "provider_allowlist_plaintext_remote" in err.value.slugs
    alt = replace(limits, session_anchor="first_non_system")
    s1 = derive_session({}, {"messages": [{"role": "system", "content": "s"}, {"role": "assistant", "content": "a"}]}, _MODEL, alt, zero_canon=False)
    s2 = derive_session({}, {"messages": [{"role": "system", "content": "s"}, {"role": "assistant", "content": "b"}]}, _MODEL, alt, zero_canon=False)
    assert s1.session_id != s2.session_id
    with pytest.raises(GoProSessionError):
        _ = derive_session({}, {"messages": []}, _MODEL, limits, zero_canon=True, attested=False)
    with pytest.raises(GoProSessionError):
        _ = derive_session({}, {"messages": [], "attested": False}, _MODEL, limits, zero_canon=True, attested=True)


def test_token_manager_wait_ttl_and_response_error_edges(
    limits: GoProLimits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Токен-менеджер: wait_timeout и ttl_too_short; агрегатор: error без status и со status."""
    fast = replace(limits, token_timeout_s=0.02, token_retry_count=1)
    mgr = GigaChatTokenManager(GoProCredentials("prod", _HOST, "u", "k"), fast)
    monkeypatch.setattr(OpenerDirector, "open", lambda _s, _r, timeout=0.0: _Resp(b'{"tok":"abc","exp":1}'))
    with pytest.raises(GoProTokenError, match="gopro_token_ttl_too_short"):
        _ = mgr.get_token()
    mgr_wait = GigaChatTokenManager(GoProCredentials("prod", _HOST, "u", "k"), fast)
    setattr(mgr_wait, "_refreshing", True)
    with pytest.raises(GoProTokenError, match="gopro_token_wait_timeout"):
        _ = mgr_wait.get_token()
    agg = StreamResponseAggregator("m", limits=limits)
    with pytest.raises(GoProUpstreamError) as e_nostat:
        agg.feed({"error": {"code": "unknown_err", "message": "boom"}})
    assert e_nostat.value.mapping.code == "upstream_invalid_response"
    with pytest.raises(GoProUpstreamError) as e_stat:
        agg.feed({"error": {"code": "busy", "status": 503, "message": "wait"}})
    assert e_stat.value.mapping.status_code == 502
    assert e_stat.value.mapping.code == "upstream_unavailable"
