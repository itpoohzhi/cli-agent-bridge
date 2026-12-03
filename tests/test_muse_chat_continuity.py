"""Unit tests for core.muse_chat_continuity (AD-003 / REQ-P2-001)."""

import random
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.muse_chat_continuity import (  # noqa: E402
    ENV_CONTINUITY,
    PrefixGuard,
    is_continuity_enabled,
    resolve_session_id,
    sanitize_subagent_id,
    scoped_session_key,
)


def _h(
    chat: str | None = "chat-1",
    sub: str | None = "sub-1",
    owner: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if chat is not None:
        headers["X-DSH-Chat-Id"] = chat
    if sub is not None:
        headers["X-Subagent-Id"] = sub
    if owner is not None:
        headers["X-Owner-Token-Hash"] = owner
    return headers


def _msgs(*texts: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": t} for t in texts]


def _resolve(
    headers: dict[str, str],
    messages: list[dict[str, str]],
    guard: PrefixGuard,
    legacy: str = "",
    enabled: bool = True,
) -> str:
    return resolve_session_id(legacy, headers, messages, guard, enabled)


@pytest.mark.parametrize("raw", ["1", "true", "ON", " yes "])
def test_env_gate_truthy(raw):
    assert is_continuity_enabled({ENV_CONTINUITY: raw}) is True


@pytest.mark.parametrize("raw", ["", "0", "no", "false", "maybe"])
def test_env_gate_default_off(raw):
    assert is_continuity_enabled({}) is False
    assert is_continuity_enabled({ENV_CONTINUITY: raw}) is False


def test_gate_off_equals_legacy():
    guard = PrefixGuard()
    assert _resolve(_h(), _msgs("a"), guard, enabled=False) == ""
    assert _resolve(_h(), _msgs("a"), guard, "pck", enabled=False) == "pck"
    assert len(guard) == 0


def test_prompt_cache_key_keeps_precedence():
    guard = PrefixGuard()
    assert _resolve(_h(), _msgs("a"), guard, legacy="pck") == "pck"
    assert len(guard) == 0


@pytest.mark.parametrize(
    "headers",
    [
        _h(sub=None),
        _h(chat=None),
        _h(sub="bad id!"),
        _h(sub="s" * 129),
        _h(chat="   "),
        _h(chat="a\tb"),
        _h(chat="c" * 513),
        {},
    ],
)
def test_missing_or_invalid_ids_fall_back_to_legacy(headers):
    guard = PrefixGuard()
    assert _resolve(headers, _msgs("a"), guard) == ""
    assert len(guard) == 0


def test_sanitize_subagent_id():
    assert sanitize_subagent_id("Agent_1.2:x-y") == "Agent_1.2:x-y"
    assert sanitize_subagent_id("s" * 128) == "s" * 128
    for bad in ("", "s" * 129, "a b", "a/b", "\u00e9", "a" + chr(10), 5, None):
        assert sanitize_subagent_id(bad) is None


def test_random_pairs_have_no_collisions():
    rng = random.Random(7)
    pairs = {
        (f"chat-{rng.getrandbits(64):x}", f"sub-{rng.getrandbits(32):x}")
        for _ in range(1000)
    }
    assert len(pairs) == 1000
    keys = {scoped_session_key(c, s) for c, s in pairs}
    assert len(keys) == 1000
    assert all(k.startswith("dsh:") and len(k) == 4 + 64 for k in keys)


def test_same_chat_many_subagents_are_distinct():
    keys = {scoped_session_key("chat", f"sub-{i}") for i in range(500)}
    assert len(keys) == 500


def test_length_prefix_blocks_delimiter_injection():
    assert scoped_session_key("a", "bc") != scoped_session_key("ab", "c")
    assert scoped_session_key("a:b", "c") != scoped_session_key("a", "b:c")
    assert scoped_session_key("a", "b", "c") != scoped_session_key("a", "bc", "")
    assert scoped_session_key("a", "b", "c") != scoped_session_key("c", "b", "a")


def test_subagents_and_owner_salts_differ_through_resolve():
    guard = PrefixGuard()
    base = _resolve(_h(), _msgs("a"), guard)
    other_sub = _resolve(_h(sub="sub-2"), _msgs("a"), guard)
    salted_1 = _resolve(_h(owner="own-1"), _msgs("a"), guard)
    salted_2 = _resolve(_h(owner="own-2"), _msgs("a"), guard)
    blank = _resolve(_h(owner="  "), _msgs("a"), guard)
    assert len({base, other_sub, salted_1, salted_2}) == 4
    assert blank == base


def test_append_only_and_retry_keep_key():
    guard = PrefixGuard()
    first = _resolve(_h(), _msgs("a"), guard)
    second = _resolve(_h(), _msgs("a", "b"), guard)
    third = _resolve(_h(), _msgs("a", "b", "c"), guard)
    retry = _resolve(_h(), _msgs("a", "b", "c"), guard)
    assert first == second == third == retry
    assert first.startswith("dsh:") and "#" not in first


@pytest.mark.parametrize(
    "history",
    [["a", "b"], ["a", "X", "c"], ["c", "b", "a"]],
    ids=["rewind", "edit", "reorder"],
)
def test_non_append_only_rotates_generation(history):
    guard = PrefixGuard()
    base = _resolve(_h(), _msgs("a", "b", "c"), guard)
    rotated = _resolve(_h(), _msgs(*history), guard)
    assert rotated == base + "#1"
    assert _resolve(_h(), _msgs(*history), guard) == rotated
    assert _resolve(_h(), _msgs(*history, "next"), guard) == rotated


def test_generation_keeps_increasing_and_chats_are_independent():
    guard = PrefixGuard()
    base = _resolve(_h(), _msgs("a", "b"), guard)
    assert _resolve(_h(), _msgs("a"), guard) == base + "#1"
    assert _resolve(_h(), _msgs("z"), guard) == base + "#2"
    assert _resolve(_h(chat="chat-2"), _msgs("z"), guard).count("#") == 0


def test_lru_bound_and_recency():
    guard = PrefixGuard(max_entries=3)
    for key in ("k0", "k1", "k2"):
        guard.observe(key, _msgs("a"))
    guard.observe("k0", _msgs("a", "b"))
    guard.observe("k3", _msgs("a"))
    assert len(guard) == 3
    assert "k1" not in guard and "k0" in guard and "k3" in guard
    for i in range(50):
        guard.observe(f"extra-{i}", [])
    assert len(guard) == 3


def test_guard_is_thread_safe_and_bounded():
    guard = PrefixGuard(max_entries=16)

    def work(n: int) -> None:
        for i in range(200):
            guard.observe(f"k{n}-{i}", _msgs("a", str(i)))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(guard) == 16


def test_no_raw_text_is_retained():
    guard = PrefixGuard()
    secret = "TOP-SECRET-PAYLOAD"
    _resolve(_h(chat="raw-chat-id", sub="raw-sub"), _msgs(secret), guard)
    snap = guard.snapshot()
    assert len(snap) == 1
    text = repr(snap)
    for raw in (secret, "raw-chat-id", "raw-sub"):
        assert raw not in text
    for key, (count, digest, gen) in snap.items():
        assert key.startswith("dsh:")
        assert (count, gen) == (1, 0)
        assert len(digest) == 64 and int(digest, 16) >= 0
