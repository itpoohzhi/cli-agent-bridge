"""Root pytest configuration: isolate tests from ambient BRIDGE_* host flags."""

from __future__ import annotations

import os

import pytest

_AMBIENT_BRIDGE_FLAGS: tuple[str, ...] = (
    "BRIDGE_TRANSPORT_ROUTING_ENABLED",
    "BRIDGE_STREAM_MIDSTREAM_RETRY_ENABLED",
    "BRIDGE_QUARANTINE_V2_ENABLED",
)


def pytest_configure(config: pytest.Config) -> None:
    """Clear inherited host BRIDGE_* flags once before collection.

    Per-test deletion breaks tests that set these flags at module/class scope
    and expect them to persist across tests in the session.
    """
    del config
    for name in _AMBIENT_BRIDGE_FLAGS:
        os.environ.pop(name, None)
