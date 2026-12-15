import json

import pytest

from core import session_affinity as sa


@pytest.fixture(autouse=True)
def _affinity_env(tmp_path, monkeypatch):
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("BRIDGE_HUB_DYNAMIC_CONFIG", str(cfg))
    monkeypatch.setenv("BRIDGE_SESSION_AFFINITY_SALT", "x" * 32)
    monkeypatch.delenv("BRIDGE_STABLE_SESSION_AFFINITY_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", raising=False)
    monkeypatch.setattr(sa, "_SALT", None)


def _body(pck=None):
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    if pck is not None:
        data["prompt_cache_key"] = pck
    return json.dumps(data).encode("utf-8")


def _headers(chat="chat-aaaa", sub="sub-1", auth="Bearer a", profile=None):
    headers = {
        "authorization": auth,
        "x-dsh-chat-id": chat,
        "x-subagent-id": sub,
    }
    if profile is not None:
        headers["x-review-profile"] = profile
    return headers


def test_flag_off_canonical_chat_still_beats_pck(monkeypatch):
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED", "1")
    body = _body(pck="series-a")

    first = sa.session_affinity(body, _headers(chat="chat-aaaa"), "opencode-go")
    second = sa.session_affinity(body, _headers(chat="chat-bbbb"), "opencode-go")

    assert first != second


def test_flag_on_pck_stable_across_chat_ids(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    body = _body(pck="series-a")

    first = sa.session_affinity(
        body, _headers(chat="chat-aaaa", sub="sub-1"), "opencode-go"
    )
    second = sa.session_affinity(
        body, _headers(chat="chat-bbbb", sub="sub-1"), "opencode-go"
    )
    other = sa.session_affinity(
        _body(pck="series-b"),
        _headers(chat="chat-aaaa", sub="sub-1"),
        "opencode-go",
    )

    assert first == second
    assert first != other


def test_flag_on_keeps_subagent_isolation(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    body = _body(pck="series-a")

    first = sa.session_affinity(
        body, _headers(chat="chat-aaaa", sub="sub-a"), "opencode-go"
    )
    second = sa.session_affinity(
        body, _headers(chat="chat-aaaa", sub="sub-b"), "opencode-go"
    )

    assert first != second


def test_flag_on_without_pck_keeps_chat_isolation(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED", "1")
    body = _body()

    first = sa.session_affinity(
        body, _headers(chat="chat-aaaa", sub="sub-a"), "opencode-go"
    )
    second = sa.session_affinity(
        body, _headers(chat="chat-bbbb", sub="sub-a"), "opencode-go"
    )
    third = sa.session_affinity(
        body, _headers(chat="chat-aaaa", sub="sub-b"), "opencode-go"
    )

    assert first != second
    assert first != third


def test_flag_on_isolates_principal_and_profile(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")
    body = _body(pck="series-a")

    principal_a = sa.session_affinity(
        body, _headers(auth="Bearer a"), "opencode-go"
    )
    principal_b = sa.session_affinity(
        body, _headers(auth="Bearer b"), "opencode-go"
    )
    standard = sa.session_affinity(
        body, _headers(profile="standard"), "opencode-go"
    )
    zero = sa.session_affinity(
        body, _headers(profile="zero-canon"), "opencode-go"
    )

    assert principal_a != principal_b
    assert standard != zero


def test_flag_on_request_scope_nonempty(monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_SERIES_AFFINITY_ENABLED", "1")

    scope = sa.request_scope(
        _body(pck="series-a"), _headers(), "opencode-go"
    )

    assert scope != ""


def test_all_off_legacy_uuid4(monkeypatch):
    body = _body(pck="series-a")
    headers = _headers()

    first = sa.session_affinity(body, headers, "opencode-go")
    second = sa.session_affinity(body, headers, "opencode-go")

    assert first != second
    assert sa.request_scope(body, headers, "opencode-go") == ""
