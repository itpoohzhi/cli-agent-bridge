"""Root pytest configuration: isolate tests from ambient BRIDGE_* host flags."""

from __future__ import annotations

from collections.abc import Generator

import pytest

_AMBIENT_BRIDGE_FLAGS: tuple[str, ...] = (
    "BRIDGE_TRANSPORT_ROUTING_ENABLED",
    "BRIDGE_STREAM_MIDSTREAM_RETRY_ENABLED",
    "BRIDGE_QUARANTINE_V2_ENABLED",
)


@pytest.fixture(autouse=True)
def isolate_ambient_bridge_flags() -> Generator[None, None, None]:
    """Clear inherited host BRIDGE_* flags before each test and restore afterwards."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        for name in _AMBIENT_BRIDGE_FLAGS:
            monkeypatch.delenv(name, raising=False)
        yield
