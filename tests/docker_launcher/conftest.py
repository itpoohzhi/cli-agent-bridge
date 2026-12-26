"""Shared isolated fixtures for docker_launcher tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _fake_agy_egress_env(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a synthetic agy-egress-env resolver so tests never hit host state."""
    root: Path = tmp_path_factory.mktemp("fake-agy-egress")
    resolver = root / "agy-egress-env"
    resolver.write_text(
        "#!/bin/sh\nprintf '%s\\n' '{\"front_alive\":true,\"front_port\":20920}'\n",
        encoding="utf-8",
    )
    resolver.chmod(0o755)
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(resolver))
