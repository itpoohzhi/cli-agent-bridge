"""Wave W22: repository retirement reachability and fail-closed Zero-Canon routing."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest

from core import retirement_contract as contract
from core.stdio_resident.zero_canon_router import (
    KIND_EPHEMERAL,
    KIND_RESIDENT,
    decide_zero_canon_route,
)
from deploy.retirement_reachability import scan_repo_retirement

REPO_ROOT = Path(__file__).resolve().parents[1]
RETIRED_PROVIDER = "claude-p-bridge-http"
RETIRED_MANIFEST = f"providers.d/{RETIRED_PROVIDER}.yaml"


def _write_retired_provider(root: Path, rel_path: str = RETIRED_MANIFEST) -> None:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"provider_id: {RETIRED_PROVIDER}\n"
        "enabled: false\n"
        "allow_base_url:\n"
        "  - host: 127.0.0.1\n"
        "    port: 9881\n"
        "    scheme: http\n"
        "    path_prefix: /v1\n",
        encoding="utf-8",
    )


def _write_retired_plist(root: Path, rel_path: str) -> None:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "Label": path.stem,
        "ProgramArguments": ["/usr/bin/true"],
        "EnvironmentVariables": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9881/v1"},
    }
    with path.open("wb") as stream:
        plistlib.dump(document, stream)


@pytest.fixture()
def fake_repo(tmp_path: Path) -> Path:
    """Valid minimal production configuration, with retirement markers absent."""
    root = tmp_path / "repo"
    root.mkdir()
    providers = {
        provider: {
            "provider_id": provider,
            "kind": "stdio_resident",
            "enabled": True,
        }
        for provider in sorted(contract.PRESERVED_RESIDENT_PROVIDERS)
    }
    (root / "fleet.json").write_text(
        json.dumps({"providers": providers}), encoding="utf-8"
    )
    (root / "catalog.lock.json").write_text(
        json.dumps({"providers": providers}), encoding="utf-8"
    )
    (root / "core").mkdir()
    (root / "core/defaults.py").write_text(
        "BRIDGE_TELEMETRY_BACKEND_TOPOLOGY = {'muse': ('stdio:muse', 'direct')}\n"
        "BRIDGE_TELEMETRY_TOPOLOGY = {'tier1_entry_callers': {'nodes': []}}\n",
        encoding="utf-8",
    )
    return root


def test_real_repo_retirement_report_and_archival_layout() -> None:
    report = scan_repo_retirement(REPO_ROOT)

    assert report.passed is True
    assert report.active_violations == ()
    assert report.preserved_resident_ok is True
    assert not (REPO_ROOT / RETIRED_MANIFEST).exists()
    for filename in (
        "com.user.dsh-muse-bridge.plist",
        "com.user.dsh-claude-p-bridge.plist",
    ):
        assert not (REPO_ROOT / "deploy/launchd" / filename).exists()
    for bridge in ("muse-bridge", "claude-p-bridge"):
        assert (REPO_ROOT / "bridges" / bridge / "DEPRECATED.md").is_file()


@pytest.mark.parametrize(
    ("rel_path", "expected_detail"),
    [
        (RETIRED_MANIFEST, f"retired provider_id: {RETIRED_PROVIDER}"),
        (
            "deploy/launchd/com.user.dsh-muse-bridge.plist",
            "retired launchd plist: com.user.dsh-muse-bridge.plist",
        ),
    ],
    ids=["retired-provider", "retired-launchd-plist"],
)
def test_reintroduced_retired_artifact_is_an_active_violation(
    fake_repo: Path,
    rel_path: str,
    expected_detail: str,
) -> None:
    if rel_path.endswith(".yaml"):
        _write_retired_provider(fake_repo, rel_path)
    else:
        _write_retired_plist(fake_repo, rel_path)

    report = scan_repo_retirement(fake_repo)

    assert report.passed is False
    assert report.preserved_resident_ok is True
    details = [match.detail for match in report.active_violations if match.file_path == rel_path]
    assert any(expected_detail in detail for detail in details)


def test_retired_zero_canon_bridge_url_fails_closed(tmp_path: Path) -> None:
    env = {
        "HUB_ZERO_CANON_ROUTING_ENABLED": "1",
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "dynamic_config.json"),
        "HUB_ZERO_CANON_CLAUDE_BRIDGE_URL": "http://127.0.0.1:9881/v1",
    }
    with pytest.raises(ValueError, match="retired_claude_bridge_port_9881"):
        decide_zero_canon_route(
            "zero-canon", "claude-stream-json", env, backend_id="claude-p"
        )

    # With routing enabled but no retired URL, the safe non-bridge route is
    # ephemeral; neither path silently falls back to the universal :9882 hub.
    route = decide_zero_canon_route(
        "zero-canon",
        "claude-stream-json",
        {key: value for key, value in env.items()
         if key != "HUB_ZERO_CANON_CLAUDE_BRIDGE_URL"},
        backend_id="claude-p",
    )
    assert route.kind == KIND_EPHEMERAL
    assert route.base_url == ""
    assert ":9882" not in str(env)
    assert decide_zero_canon_route(
        "standard", "claude-stream-json", env, backend_id="claude-p"
    ).kind == KIND_RESIDENT
