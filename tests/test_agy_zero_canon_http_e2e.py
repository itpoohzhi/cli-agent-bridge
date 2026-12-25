from __future__ import annotations

# HTTP E2E coverage for in-process agy Zero-Canon isolation.
import http.client
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from tests.agy_zero_canon_e2e_support import (
    Harness,
    assert_content,
    assert_isolated,
    assert_sse_error,
    assert_standard,
    error_message,
    payload,
    read_report,
    start_hub,
)


@pytest.fixture
def hub_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Harness]]:
    harnesses: list[Harness] = []

    def make(*, enabled: bool = True, auth: bool = True) -> Harness:
        harness = start_hub(tmp_path, monkeypatch, enabled=enabled, auth=auth)
        harnesses.append(harness)
        return harness

    yield make
    for harness in reversed(harnesses):
        harness.close()


@pytest.mark.parametrize("stream", [False, True])
def test_zero_canon_http_isolation(hub_factory: Callable[..., Harness], stream: bool) -> None:
    hub = hub_factory()
    status, raw = hub.post(payload(stream), {"X-Review-Profile": "Zero-Canon"})
    assert status == 200
    assert_content(raw, stream)
    assert len(hub.reports) == 1
    assert_isolated(read_report(hub.reports[0]), hub.real_home, hub.root)


@pytest.mark.parametrize("stream", [False, True])
def test_standard_http_passthrough(hub_factory: Callable[..., Harness], stream: bool) -> None:
    hub = hub_factory()
    status, raw = hub.post(payload(stream))
    assert status == 200
    assert_content(raw, stream)
    assert len(hub.reports) == 1
    assert_standard(read_report(hub.reports[0]), hub.real_home)


def test_standard_session_id_passthrough(hub_factory: Callable[..., Harness]) -> None:
    hub = hub_factory()
    status, raw = hub.post(payload(False), {"X-Session-Id": "standard-session-123"})
    assert status == 200
    assert_content(raw, False)
    assert len(hub.reports) == 1
    assert_standard(read_report(hub.reports[0]), hub.real_home)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case",
    [(False, True, 503, "zero_canon_disabled"), (True, False, 502, "zero_canon_auth_missing")],
)
def test_zero_canon_setup_errors_json_and_sse(
    hub_factory: Callable[..., Harness],
    stream: bool,
    case: tuple[bool, bool, int, str],
) -> None:
    enabled, auth, expected_status, message = case
    hub = hub_factory(enabled=enabled, auth=auth)
    status, raw = hub.post(payload(stream), {"X-Review-Profile": "Zero-Canon"})
    assert not hub.reports
    if stream:
        assert status == 200
        assert_sse_error(raw, message)
    else:
        assert status == expected_status
        assert message in error_message(raw)


def test_conflicting_profile_fails_closed(hub_factory: Callable[..., Harness]) -> None:
    hub = hub_factory()
    status, raw = hub.post(payload(False, extra_body={"review_profile": "standard"}), {"X-Review-Profile": "Zero-Canon"})
    assert status == 400
    assert "zero_canon_capability_forbidden" in raw.decode("utf-8")
    assert not hub.reports


def test_zero_canon_tools_rejected(hub_factory: Callable[..., Harness]) -> None:
    hub = hub_factory()
    tools = [{"type": "function", "function": {"name": "probe_echo", "parameters": {"type": "object", "properties": {}}}}]
    status, raw = hub.post(payload(False, tools=tools), {"X-Review-Profile": "Zero-Canon"})
    assert status == 400
    assert "choices" not in cast(dict[str, Any], json.loads(raw))
    assert not hub.reports


def test_keep_alive_resets_zero_canon_profile(hub_factory: Callable[..., Harness]) -> None:
    hub = hub_factory()
    conn = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=15)
    try:
        first_status, first_raw = hub.post(payload(False), {"X-Review-Profile": "Zero-Canon"}, connection=conn)
        second_status, second_raw = hub.post(payload(False), connection=conn)
    finally:
        conn.close()
    assert first_status == second_status == 200
    assert_content(first_raw, False)
    assert_content(second_raw, False)
    assert len(hub.reports) == 2
    assert_isolated(read_report(hub.reports[0]), hub.real_home, hub.root)
    assert_standard(read_report(hub.reports[1]), hub.real_home)


def test_clean_home_oserror_is_502_without_spawn(
    hub_factory: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = hub_factory()

    def fail(_namespace: Path | None) -> Path:
        raise OSError("simulated mkdtemp failure")

    monkeypatch.setattr("core.agy_clean_home._build_root", fail)
    status, raw = hub.post(payload(False), {"X-Review-Profile": "Zero-Canon"})
    assert status == 502
    assert "zero_canon_home_failed" in error_message(raw)
    assert "OSError" in error_message(raw)
    assert not hub.reports
