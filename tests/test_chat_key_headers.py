"""Тесты нормализации имен HTTP-заголовков в `core/chat_key.py` (W9)."""

from __future__ import annotations

from email.message import Message
from typing import Any

from core.chat_key import ROUTE_KEYED, ROUTE_NOKEY, ChatKey, resolve_chat_key
from core.resident_identity import IdentityInputs, resolve_resident_identity

_SOURCES = ("x-dsh-chat-id", "x-session-id")
_SECRET = b"test-secret-16by"
_VALUE = "Session-AbC-123"


def _key(headers: Any, *, lenient: bool = False) -> ChatKey:
    return resolve_chat_key({}, headers, None, sources=_SOURCES, lenient=lenient)


def test_chat_id_header_name_is_case_insensitive() -> None:
    lower = _key({"x-dsh-chat-id": _VALUE})
    mixed = _key({"X-Dsh-Chat-Id": _VALUE})
    upper = _key({"X-DSH-CHAT-ID": _VALUE})
    for key in (lower, mixed, upper):
        assert key.keyed is True
        assert key.invalid is False
        assert key.route == ROUTE_KEYED
        assert key.source == "x-dsh-chat-id"
        assert key.value == _VALUE
    assert lower == mixed == upper


def test_session_id_header_name_is_case_insensitive() -> None:
    lower = _key({"x-session-id": _VALUE})
    mixed = _key({"X-Session-Id": _VALUE})
    for key in (lower, mixed):
        assert key.keyed is True
        assert key.invalid is False
        assert key.route == ROUTE_KEYED
        assert key.source == "x-session-id"
        assert key.value == _VALUE
    assert lower == mixed


def test_equal_duplicate_headers_are_accepted() -> None:
    key = _key({"X-Dsh-Chat-Id": "chat-1", "x-dsh-chat-id": " chat-1 "})
    assert key.keyed is True
    assert key.invalid is False
    assert key.route == ROUTE_KEYED
    assert key.source == "x-dsh-chat-id"
    assert key.value == "chat-1"


def test_conflicting_duplicate_headers_are_rejected_without_fallback() -> None:
    key = _key(
        {
            "X-Dsh-Chat-Id": "chat-1",
            "x-dsh-chat-id": "chat-2",
            "x-session-id": "sess-9",
        }
    )
    assert key.keyed is False
    assert key.invalid is True
    assert key.route == ROUTE_NOKEY
    assert key.source == "x-dsh-chat-id"
    assert key.value == ""


def test_invalid_header_value_is_rejected_without_fallback() -> None:
    key = resolve_chat_key(
        {},
        {"x-dsh-chat-id": "x" * 32, "x-session-id": "sess-9"},
        None,
        sources=_SOURCES,
        max_len=8,
    )
    assert key.keyed is False
    assert key.invalid is True
    assert key.route == ROUTE_NOKEY
    assert key.source == "x-dsh-chat-id"


def test_lenient_mode_keeps_raw_values_and_detects_conflict() -> None:
    equal = _key(
        {"X-Dsh-Chat-Id": "chat-1", "x-dsh-chat-id": "chat-1"}, lenient=True
    )
    assert equal.keyed is True
    assert equal.invalid is False
    assert equal.value == "chat-1"
    conflict = _key(
        {"X-Dsh-Chat-Id": "chat-1", "x-dsh-chat-id": " chat-1 "}, lenient=True
    )
    assert conflict.keyed is False
    assert conflict.invalid is True
    assert conflict.route == ROUTE_NOKEY
    assert conflict.source == "x-dsh-chat-id"


def test_message_equal_duplicates_pass() -> None:
    message = Message()
    message.add_header("X-Dsh-Chat-Id", "chat-1")
    message.add_header("x-dsh-chat-id", "chat-1")
    key = _key(message)
    assert key.keyed is True
    assert key.invalid is False
    assert key.route == ROUTE_KEYED
    assert key.value == "chat-1"


def test_message_conflicting_duplicates_are_rejected() -> None:
    message = Message()
    message.add_header("X-Dsh-Chat-Id", "chat-1")
    message.add_header("x-dsh-chat-id", "chat-2")
    message.add_header("X-Session-Id", "sess-9")
    key = _key(message)
    assert key.keyed is False
    assert key.invalid is True
    assert key.route == ROUTE_NOKEY
    assert key.source == "x-dsh-chat-id"


def test_body_and_extra_keys_are_not_case_folded() -> None:
    body_key = resolve_chat_key({"CHAT_ID": "x", "PROMPT_CACHE_KEY": "y"})
    assert body_key.keyed is False
    assert body_key.invalid is False
    assert body_key.route == ROUTE_NOKEY
    assert body_key.source == ""
    extra_key = resolve_chat_key({}, None, {"CHAT_ID": "x"})
    assert extra_key.keyed is False
    assert extra_key.invalid is False
    assert extra_key.route == ROUTE_NOKEY


def _identity(headers: Any) -> Any:
    return resolve_resident_identity(
        IdentityInputs(
            request={"model": "test-model", "messages": []},
            headers=headers,
            extra=None,
            secret=_SECRET,
            trusted_principal_hash="principal-test-1",
        )
    )


def test_resident_identity_parity_and_conflict() -> None:
    lower = _identity({"x-dsh-chat-id": _VALUE})
    mixed = _identity({"X-Dsh-Chat-Id": _VALUE})
    assert lower.scoped_session_id == mixed.scoped_session_id
    assert lower.ephemeral is False
    session_lower = _identity({"x-session-id": _VALUE})
    session_mixed = _identity({"X-Session-Id": _VALUE})
    assert session_lower.scoped_session_id == session_mixed.scoped_session_id
    conflict = _identity(
        {
            "X-Dsh-Chat-Id": "chat-1",
            "x-dsh-chat-id": "chat-2",
            "x-session-id": "sess-9",
        }
    )
    assert conflict.ephemeral is True
