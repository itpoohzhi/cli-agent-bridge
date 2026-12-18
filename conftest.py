"""Root pytest configuration: isolate tests from ambient BRIDGE_* host flags."""

from __future__ import annotations

import os
from pathlib import Path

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


@pytest.fixture(scope="session")
def empty_parity_dotenv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("dotenv") / "empty.env"
    path.touch()
    return path


@pytest.fixture(autouse=True)
def isolate_parity_dotenv(monkeypatch: pytest.MonkeyPatch, empty_parity_dotenv: Path) -> None:
    if "BRIDGE_DOTENV_PARITY_PATH" not in os.environ:
        monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", str(empty_parity_dotenv))
