"""System-prefix session affinity anchor (BRIDGE_SESSION_AFFINITY_SYSTEM_ANCHOR_ENABLED)."""

import itertools
import json
import uuid

import pytest

import core.session_affinity as sa
from core.session_affinity_anchor import (
    FLAG_SYSTEM_ANCHOR,
    MIN_SYSTEM_ANCHOR_CHARS,
    is_system_anchor_enabled,
)

LONG_SYS = "You are a helpful assistant. " * 60  # > 1024 chars
SHORT_SYS = "Be brief."
_CFG_SEQ = itertools.count()


@pytest.fixture
def flags(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "_get_salt", lambda: b"k" * 32)

    def _set(*, stable=True, anchor=False):
        path = tmp_path / f"cfg_{next(_CFG_SEQ)}.json"
        path.write_text(
            json.dumps(
                {
                    "BRIDGE_STABLE_SESSION_AFFINITY_ENABLED": stable,
                    FLAG_SYSTEM_ANCHOR: anchor,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
        monkeypatch.setenv("BRIDGE_STABLE_SESSION_AFFINITY_ENABLED", str(stable).lower())
        monkeypatch.setenv(FLAG_SYSTEM_ANCHOR, str(anchor).lower())

    return _set


def _affinity(messages, *, model="deepseek-v4.1-flash", headers=None, **extra):
    data = {"model": model, "messages": messages, **extra}
    raw = json.dumps(data).encode("utf-8")
    return sa.session_affinity(raw, headers or {}, "opencode-go")


def _single(system, user):
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def test_flag_default_off(flags):
    flags(stable=True, anchor=False)
    assert is_system_anchor_enabled() is False
    assert MIN_SYSTEM_ANCHOR_CHARS == 1024


def test_legacy_parity_flag_off_different_uuids(flags):
    flags(stable=True, anchor=False)
    a = _affinity(_single(LONG_SYS, "Question A?"))
    b = _affinity(_single(LONG_SYS, "Question B?"))
    assert a != b


def test_flag_on_same_long_system_same_uuid5(flags):
    flags(stable=True, anchor=True)
    a = _affinity(_single(LONG_SYS, "Question A?"))
    b = _affinity(_single(LONG_SYS, "Question B?"))
    assert a == b
    assert uuid.UUID(a).version == 5


def test_multi_turn_still_includes_first_user(flags):
    flags(stable=True, anchor=True)
    turn2 = [
        {"role": "system", "content": LONG_SYS},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    other = [
        {"role": "system", "content": LONG_SYS},
        {"role": "user", "content": "uA"},
        {"role": "assistant", "content": "aA"},
        {"role": "user", "content": "uB"},
    ]
    turn3 = turn2 + [
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
    ]
    assert _affinity(turn2) != _affinity(other)
    assert _affinity(turn2) == _affinity(turn3)


def test_short_system_flag_on_still_differs(flags):
    flags(stable=True, anchor=True)
    assert len(SHORT_SYS) < MIN_SYSTEM_ANCHOR_CHARS
    a = _affinity(_single(SHORT_SYS, "Question A?"))
    b = _affinity(_single(SHORT_SYS, "Question B?"))
    assert a != b


@pytest.mark.parametrize("anchor", [False, True])
def test_explicit_keys_take_precedence(flags, anchor):
    flags(stable=True, anchor=anchor)
    a = _affinity(_single(LONG_SYS, "A?"), prompt_cache_key="pck-1")
    b = _affinity(_single(LONG_SYS, "B?"), prompt_cache_key="pck-1")
    c = _affinity(_single(LONG_SYS, "A?"), prompt_cache_key="pck-2")
    assert a == b != c
    s1 = _affinity(_single(LONG_SYS, "A?"), session_id="sess-1")
    s2 = _affinity(_single(LONG_SYS, "B?"), session_id="sess-1")
    assert s1 == s2 != a
    h = {"x-opencode-session": "header-sess"}
    h1 = _affinity(_single(LONG_SYS, "A?"), headers=h)
    h2 = _affinity(_single(LONG_SYS, "B?"), headers=h)
    assert h1 == h2 != a


def test_cross_api_key_isolation(flags):
    flags(stable=True, anchor=True)
    msgs = _single(LONG_SYS, "Same question?")
    a = _affinity(msgs, headers={"authorization": "Bearer key-one"})
    b = _affinity(msgs, headers={"authorization": "Bearer key-two"})
    assert a != b


def test_cross_model_isolation(flags):
    flags(stable=True, anchor=True)
    msgs = _single(LONG_SYS, "Same question?")
    a = _affinity(msgs, model="deepseek-v4.1-flash")
    b = _affinity(msgs, model="deepseek-v4.1-pro")
    assert a != b


def test_block_list_system_content_triggers_anchor(flags):
    flags(stable=True, anchor=True)
    blocks = [
        {"type": "text", "text": LONG_SYS, "cache_control": {"type": "ephemeral"}}
    ]
    a = _affinity([{"role": "system", "content": blocks}, {"role": "user", "content": "A?"}])
    b = _affinity([{"role": "system", "content": blocks}, {"role": "user", "content": "B?"}])
    assert a == b
    assert uuid.UUID(a).version == 5


def test_exact_threshold_boundary(flags):
    """Ровно MIN_SYSTEM_ANCHOR_CHARS включает якорь (>=), на 1 символ меньше — нет."""
    flags(stable=True, anchor=True)
    exact = "x" * MIN_SYSTEM_ANCHOR_CHARS
    a = _affinity(_single(exact, "A?"))
    b = _affinity(_single(exact, "B?"))
    assert a == b
    assert uuid.UUID(a).version == 5
    below = "x" * (MIN_SYSTEM_ANCHOR_CHARS - 1)
    c = _affinity(_single(below, "A?"))
    d = _affinity(_single(below, "B?"))
    assert c != d


def test_top_level_system_string_triggers_anchor(flags):
    flags(stable=True, anchor=True)
    a = _affinity([{"role": "user", "content": "A?"}], system=LONG_SYS)
    b = _affinity([{"role": "user", "content": "B?"}], system=LONG_SYS)
    assert a == b


def test_stable_flag_off_gives_random_uuid4(flags):
    flags(stable=False, anchor=True)
    a = _affinity(_single(LONG_SYS, "A?"))
    b = _affinity(_single(LONG_SYS, "A?"))
    assert a != b
    assert uuid.UUID(a).version == 4


def _input_anchor_long(tag: str = "base") -> str:
    """Системный текст заведомо длиннее порога якоря."""
    from core.session_affinity_anchor import MIN_SYSTEM_ANCHOR_CHARS

    return f"{tag} " + "policy-rule " * (MIN_SYSTEM_ANCHOR_CHARS + 1)


def _input_anchor_is_v5(sid: str | None) -> bool:
    """Проверяет, что строка является UUIDv5."""
    return sid is not None and len(sid) == 36 and sid[14] == "5"


def _input_anchor_sid(
    data: dict[str, object],
    headers: dict[str, str] | None = None,
    *,
    enabled: bool = True,
) -> str:
    """Идентификатор сессии через прямой вызов ``session_affinity``."""
    import importlib
    import json
    import re
    from unittest.mock import patch

    sa = importlib.import_module("core.session_affinity")
    anchor = importlib.import_module("core.session_affinity_anchor")
    scope = {"authorization": "Bearer scope-a", **(headers or {})}
    raw = json.dumps(data).encode("utf-8")
    with (
        patch.object(anchor, "is_system_anchor_enabled", return_value=enabled),
        patch.object(sa, "_canonical_enabled", return_value=True),
        patch.object(sa, "_get_salt", return_value=b"k" * 32),
        patch.object(
            sa,
            "flag_enabled",
            side_effect=lambda name: name in {sa.FLAG_STABLE_SESSION, sa.FLAG_CACHE_SERIES_AFFINITY},
        ),
        patch.dict("os.environ", {"BRIDGE_STABLE_SESSION_AFFINITY_ENABLED": "true"}),
    ):
        result = sa.session_affinity(raw, scope, "opencode-go")
    assert result is not None
    text = str(result)
    found = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text)
    return found.group(0) if found else text


def _input_anchor_data(system: str, *users: str) -> dict[str, object]:
    """Тело Responses: системный элемент и заданные user-элементы."""
    items: list[dict[str, object]] = [{"role": "system", "content": system}]
    items.extend({"role": "user", "content": user} for user in users)
    return {"model": "model-a", "input": items}


def test_input_anchor_unit_flag_off_and_short_and_multi() -> None:
    from unittest.mock import patch

    from core.session_affinity_anchor import input_dialog_anchor

    long_text = _input_anchor_long()
    data = _input_anchor_data(long_text, "hello")
    assert input_dialog_anchor(data, system_anchor_enabled=False) is None
    expected = [{"role": "system", "type": "instruction", "content": long_text}]
    assert input_dialog_anchor(data, system_anchor_enabled=True) == expected

    flag = "core.session_affinity_anchor.is_system_anchor_enabled"
    with patch(flag, return_value=False):
        assert input_dialog_anchor(data) is None
        assert input_dialog_anchor(data, system_anchor_enabled=True) == expected
    with patch(flag, return_value=True):
        assert input_dialog_anchor(data) == expected
        assert input_dialog_anchor(data, system_anchor_enabled=False) is None

    short = _input_anchor_data("abc", "hello")
    assert input_dialog_anchor(short, min_chars=4, system_anchor_enabled=True) is None
    assert input_dialog_anchor(short, min_chars=3, system_anchor_enabled=True)

    extras: list[dict[str, object]] = [
        {"role": "user", "content": "again"},
        {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "ok"},
        {"type": "reasoning", "summary": []},
    ]
    for extra in extras:
        items: list[dict[str, object]] = [
            {"role": "system", "content": long_text},
            {"role": "user", "content": "hello"},
            extra,
        ]
        assert input_dialog_anchor({"input": items}, system_anchor_enabled=True) is None

    # Нет input, нет несистемных элементов, неподдерживаемый тип, нет системы.
    for bad in (
        {"instructions": long_text},
        _input_anchor_data(long_text),
        {"instructions": long_text, "input": None},
        {"input": "hello"},
    ):
        assert input_dialog_anchor(bad, system_anchor_enabled=True) is None

    blocks: dict[str, object] = {
        "input": [
            {
                "role": "developer",
                "content": [{"type": "input_text", "text": long_text}],
            },
            {"type": "input_text", "text": "hello"},
        ]
    }
    anchored = input_dialog_anchor(blocks, system_anchor_enabled=True)
    assert anchored is not None
    assert [part["content"] for part in anchored] == [long_text]


def test_input_anchor_same_long_system_different_users() -> None:
    long_text = _input_anchor_long()
    a = _input_anchor_sid(_input_anchor_data(long_text, "first question"))
    b = _input_anchor_sid(_input_anchor_data(long_text, "second question"))
    other = _input_anchor_data(_input_anchor_long("other"), "first question")
    assert a == b
    assert _input_anchor_is_v5(a)
    assert _input_anchor_sid(other) != a


def test_input_anchor_instructions_and_string_input() -> None:
    long_text = _input_anchor_long()
    a = _input_anchor_sid(
        {"model": "model-a", "instructions": long_text, "input": "Step 1"}
    )
    b = _input_anchor_sid(
        {"model": "model-a", "instructions": long_text, "input": "Step 2"}
    )
    assert a == b
    assert _input_anchor_is_v5(a)


def test_input_anchor_short_system_and_flag_off_and_multi_turn_differ() -> None:
    long_text = _input_anchor_long()
    short_a = _input_anchor_sid(_input_anchor_data("abc", "first"))
    short_b = _input_anchor_sid(_input_anchor_data("abc", "second"))
    assert short_a != short_b

    off_a = _input_anchor_sid(_input_anchor_data(long_text, "first"), enabled=False)
    off_b = _input_anchor_sid(_input_anchor_data(long_text, "second"), enabled=False)
    assert off_a != off_b

    multi_a = _input_anchor_sid(_input_anchor_data(long_text, "first", "next"))
    multi_b = _input_anchor_sid(_input_anchor_data(long_text, "second", "next"))
    assert multi_a != multi_b


def test_input_anchor_scope_and_explicit_keys_isolation() -> None:
    data = _input_anchor_data(_input_anchor_long(), "hello")
    other = _input_anchor_data(_input_anchor_long("other"), "bye")
    base = _input_anchor_sid(data)
    profile_a = _input_anchor_sid(data, {"x-review-profile": "standard"})
    profile_b = _input_anchor_sid(data, {"x-review-profile": "zero-canon"})
    assert profile_a != profile_b
    assert _input_anchor_sid(data, {"authorization": "Bearer scope-b"}) != base
    assert _input_anchor_sid({**data, "model": "model-b"}) != base

    key_a = "11111111-1111-4111-8111-111111111111"
    key_b = "22222222-2222-4222-8222-222222222222"
    cached = _input_anchor_sid({**data, "prompt_cache_key": key_a})
    assert cached == _input_anchor_sid({**other, "prompt_cache_key": key_a})
    assert cached != _input_anchor_sid({**data, "prompt_cache_key": key_b})
    assert cached != base

    chat = _input_anchor_sid(data, {"x-dsh-chat-id": key_a})
    assert chat == _input_anchor_sid(other, {"x-dsh-chat-id": key_a})
    assert chat != _input_anchor_sid(data, {"x-dsh-chat-id": key_b})
    assert chat != base


def test_input_anchor_single_continuation_items_not_anchored(flags):
    import core.session_affinity_anchor as saa

    flags(stable=True, anchor=True)

    def _sid(payload: dict[str, object]) -> str:
        return sa.session_affinity(json.dumps(payload).encode("utf-8"), {}, "opencode-go")

    base_str = {"model": "m", "instructions": LONG_SYS, "input": "Question A"}
    base_user = {"model": "m", "instructions": LONG_SYS, "input": [{"role": "user", "content": "Question B"}]}
    base_input_text = {"model": "m", "instructions": LONG_SYS, "input": [{"type": "input_text", "text": "Question C"}]}
    assert saa.input_dialog_anchor(base_str) is not None
    assert saa.input_dialog_anchor(base_user) is not None
    assert saa.input_dialog_anchor(base_input_text) is not None
    anchor_sid = _sid(base_str)
    assert anchor_sid == _sid(base_user) == _sid(base_input_text)

    fco_a = {
        "model": "m",
        "instructions": LONG_SYS,
        "input": [{"type": "function_call_output", "call_id": "call_1", "output": "res-1", "content": "res-1"}],
    }
    fco_b = {
        "model": "m",
        "instructions": LONG_SYS,
        "input": [{"type": "function_call_output", "call_id": "call_2", "output": "res-2", "content": "res-2"}],
    }
    fco_plain = {
        "model": "m",
        "instructions": LONG_SYS,
        "input": [{"type": "function_call_output", "call_id": "call_3", "output": "res-3"}],
    }
    fc_only = {
        "model": "m",
        "instructions": LONG_SYS,
        "input": [{"type": "function_call", "call_id": "call_1", "name": "f", "arguments": "{}"}],
    }
    reasoning_only = {
        "model": "m",
        "instructions": LONG_SYS,
        "input": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "t"}]}],
    }
    for continuation in (fco_a, fco_b, fco_plain, fc_only, reasoning_only):
        assert saa.input_dialog_anchor(continuation) is None
        assert _sid(continuation) != anchor_sid
    assert _sid(fco_a) != _sid(fco_b)

