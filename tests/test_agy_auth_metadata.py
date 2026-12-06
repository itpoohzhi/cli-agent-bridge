import builtins
import io
import re
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import telemetry_hooks
from core.agy_auth_metadata import (
    AGY_SLOT_HEADER,
    capture_agy_slot_header,
    extract_agy_slot_header,
    get_agy_auth_metadata,
    is_safe_agy_slot_id,
    sanitize_agy_account_id,
)


def test_email_is_hashed_deterministically():
    email = "user@example.com"

    account_id = sanitize_agy_account_id(email)

    assert isinstance(account_id, str)
    assert re.fullmatch(r"agy:[0-9a-f]{12}", account_id)
    assert "@" not in account_id
    assert email not in account_id
    assert sanitize_agy_account_id(email) == account_id


@pytest.mark.parametrize("slot", ["slot-2", "docker_slot_1"])
def test_safe_slot_id_has_no_pii(slot):
    account_id = sanitize_agy_account_id(slot)

    assert isinstance(account_id, str)
    assert account_id
    assert "@" not in account_id
    assert re.fullmatch(r"[A-Za-z0-9:_-]+", account_id)


@pytest.mark.parametrize(
    "value",
    [None, "", " ", "../secret", "slot\nsecret", "slot\rsecret"],
)
def test_empty_and_unsafe_account_ids_are_rejected(value):
    assert sanitize_agy_account_id(value) is None


@pytest.mark.parametrize(
    ("meta", "headers", "raw_id"),
    [
        ({"agy_account_id": "user@example.com"}, {}, "user@example.com"),
        ({"agy_slot_id": "slot-2"}, {}, "slot-2"),
        ({}, {"X-Agy-Slot-Id": "docker_slot_1"}, "docker_slot_1"),
    ],
)
def test_metadata_extracts_only_supplied_identity(meta, headers, raw_id):
    account_id, plan = get_agy_auth_metadata(meta, headers)

    assert account_id == sanitize_agy_account_id(raw_id)
    assert account_id is not None
    assert "@" not in account_id
    assert plan == "agy"


@pytest.mark.parametrize("headers", [
    {"x-agy-slot-id": " slot-2 "}, [("X-AGY-SLOT-ID", " slot-2 ")],
])
def test_extract_slot_header_containers(headers):
    assert extract_agy_slot_header(headers) == "slot-2"


@pytest.mark.parametrize("value", ["off", "OFF", " off ", "", "../secret", None])
def test_disabled_or_unsafe_slot_is_ignored(value):
    assert extract_agy_slot_header({AGY_SLOT_HEADER: value}) is None
    assert get_agy_auth_metadata({}, {AGY_SLOT_HEADER: value}) == (None, None)
    assert get_agy_auth_metadata({"agy_slot_id": value}, {}) == (None, None)
    assert get_agy_auth_metadata({"agy_account_id": value}, {}) == (None, None)


def test_capture_slot_updates_metadata_and_overrides_client_identity():
    meta = {"agy_account_id": "stale"}
    handler = SimpleNamespace(_telemetry_meta=lambda **values: meta.update(values))
    assert capture_agy_slot_header(handler, [(AGY_SLOT_HEADER, " upstream ")]) == "upstream"
    assert get_agy_auth_metadata(meta, {AGY_SLOT_HEADER: "spoofed"}) == (
        "agy-slot:stale", "agy",
    )
    del meta["agy_account_id"]
    assert get_agy_auth_metadata(meta, {AGY_SLOT_HEADER: "spoofed"}) == (
        "agy-slot:upstream", "agy",
    )


@pytest.mark.parametrize("key", ["X-Agy-Slot-Id", "x-AGY-slot-ID"])
def test_http_message_slot_metadata(key):
    headers = HTTPMessage()
    headers[key] = " upstream "
    meta = {}
    handler = SimpleNamespace(_telemetry_meta=lambda **values: meta.update(values))
    assert extract_agy_slot_header(headers) == "upstream"
    assert get_agy_auth_metadata({}, headers) == ("agy-slot:upstream", "agy")
    assert capture_agy_slot_header(handler, headers) == "upstream"
    assert meta == {"agy_slot_id": "upstream"}
    assert get_agy_auth_metadata(meta, {AGY_SLOT_HEADER: "spoofed"}) == (
        "agy-slot:upstream", "agy",
    )


@pytest.mark.parametrize("raw", [None, "", " ", "OFF", " off ", "a@b", "../x", "a\nb", "a" * 65])
def test_safe_slot_validator_rejects_invalid_values(raw):
    assert is_safe_agy_slot_id(raw) is None


@pytest.mark.parametrize("raw", ["slot-2", " a._- ", "a" * 64])
def test_safe_slot_validator_strips_valid_values(raw):
    assert is_safe_agy_slot_id(raw) == raw.strip()


def test_capture_slot_without_callback_and_invalid_header():
    assert capture_agy_slot_header(object(), {AGY_SLOT_HEADER: "slot-2"}) == "slot-2"
    handler = SimpleNamespace(_telemetry_meta=lambda **kw: pytest.fail(str(kw)))
    assert capture_agy_slot_header(handler, {AGY_SLOT_HEADER: "OFF"}) is None


def test_extract_email_returns_raw_value_for_single_hashing():
    email = "user@example.com"
    assert extract_agy_slot_header({AGY_SLOT_HEADER: email}) == email
    assert get_agy_auth_metadata({}, {AGY_SLOT_HEADER: email}) == (
        sanitize_agy_account_id(email), "agy",
    )


def test_metadata_without_identity_returns_none_pair():
    assert get_agy_auth_metadata({}, {}) == (None, None)
    assert get_agy_auth_metadata(None, None) == (None, None)


@pytest.mark.parametrize(
    ("raw_plan", "expected"),
    [("pro", "pro"), (" ultra ", "ultra"), ("bad plan", "agy"), (None, "agy")],
)
def test_metadata_plan_is_sanitized(raw_plan, expected):
    meta = {"agy_slot_id": "slot-2", "agy_plan": raw_plan}

    assert get_agy_auth_metadata(meta, {}) == (
        sanitize_agy_account_id("slot-2"),
        expected,
    )


def test_metadata_does_not_read_files(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("AGY metadata must not read files")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(io, "open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)

    account_id, _plan = get_agy_auth_metadata({"agy_slot_id": "slot-2"}, {})

    assert account_id == sanitize_agy_account_id("slot-2")


class _Hooks(telemetry_hooks.TelemetryHooksMixin):
    headers = {}
    command = "POST"
    path = "/v1/chat/completions"
    client_address = ("127.0.0.1", 12345)
    _req_started_mono = 0.0
    _telemetry_sink = SimpleNamespace(
        is_enabled=lambda: True,
        record_request=lambda ev: None,
    )


def test_agy_telemetry_records_safe_account_without_codex_lookup(monkeypatch):
    def forbidden_codex_lookup(*args, **kwargs):
        raise AssertionError("AGY telemetry must not inspect Codex authentication")

    monkeypatch.setattr(
        telemetry_hooks, "get_codex_auth_metadata", forbidden_codex_lookup
    )
    hooks = _Hooks()

    ev = hooks._telemetry_event(
        {"backend_id": "agy", "agy_slot_id": "slot-2"}, 200
    )

    assert ev["account_id"] == sanitize_agy_account_id("slot-2")
    assert ev["plan"] == "agy"


def test_codex_telemetry_still_looks_up_codex_auth(monkeypatch):
    lookups = []

    def codex_metadata(*args, **kwargs):
        lookups.append((args, kwargs))
        return ("codex-test-account", "plus")

    monkeypatch.setattr(telemetry_hooks, "get_codex_auth_metadata", codex_metadata)
    hooks = _Hooks()

    ev = hooks._telemetry_event({"backend_id": "codex"}, 200)

    assert lookups
    assert ev["account_id"] == "codex-test-account"
    assert ev["plan"] == "plus"
