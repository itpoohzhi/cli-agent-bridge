"""Миграция claude-haiku-5-5 на claude-p: 1M контекст, prompt-cache флаг, effort off, веса маршрутов."""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.claude_effort import normalize_claude_cli_effort  # noqa: E402
from core.routing_weights_domain import build_catalog_routing_view  # noqa: E402
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver  # noqa: E402
from core.stdio_resident.claude_standby_adapter import _default_argv  # noqa: E402
from core.stdio_resident.standby_pool_fsm import ProfileKey  # noqa: E402

KEY = "BRIDGE_CLAUDE_ZC_EXCLUDE_DYNAMIC_SYSTEM_PROMPT_SECTIONS"
FLAG = "--exclude-dynamic-system-prompt-sections"
HAIKU = "claude-haiku-5-5"


@pytest.fixture()
def bridge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic_config.json"))
    monkeypatch.delenv(KEY, raising=False)
    spec = importlib.util.spec_from_file_location("claude_p_bridge_haiku_mig", ROOT / "bridges" / "claude-p-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "AUTH_KEY", "test-key")
    return mod


@pytest.fixture()
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic_config.json"))
    monkeypatch.delenv(KEY, raising=False)


@pytest.fixture()
def models_port(bridge: ModuleType) -> Iterator[int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_models_endpoint_reports_1m_context_for_haiku(models_port: int) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", models_port, timeout=5)
    conn.request("GET", "/v1/models", headers={"Authorization": "Bearer test-key"})
    resp = conn.getresponse()
    data = json.loads(resp.read())["data"]
    conn.close()
    assert resp.status == 200 and {m["id"]: m["context_length"] for m in data}[HAIKU] == 1_000_000


def test_build_claude_cmd_excludes_dynamic_sections_and_honors_kill_switch(bridge: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    assert FLAG in bridge._build_claude_cmd(HAIKU, "low")
    monkeypatch.setenv(KEY, "0")
    assert FLAG not in bridge._build_claude_cmd(HAIKU, "low")


def test_bridge_effort_off_maps_to_low_for_haiku(bridge: ModuleType) -> None:
    assert [bridge._effort(v, HAIKU) for v in ("off", "none", "", None, "bogus")] == ["low"] * 5
    assert bridge.SUPPORTED_MODELS[HAIKU] == "low" and bridge._effort("max", HAIKU) == "max"
    assert "off" not in bridge._build_claude_cmd(HAIKU, bridge._effort("off", HAIKU))


@pytest.mark.parametrize(("model", "raw", "expected"), [
    ("claude-sonnet-5-5", "max", "xhigh"), ("claude-sonnet-5-5", "off", "high"),
    ("claude-opus-5-5", "xhigh", "high"), ("claude-opus-5-5", "none", "high"), (HAIKU, "medium", "medium"),
])
def test_normalize_claude_cli_effort_per_model(model: str, raw: str, expected: str) -> None:
    assert normalize_claude_cli_effort(raw, model) == expected


@pytest.mark.parametrize("raw", ["off", "OFF", "none"])
def test_driver_zero_canon_argv_normalizes_off(raw: str, _clean_env: None) -> None:
    argv = ClaudeStreamJsonDriver().build_zero_canon_argv(["claude", "--print"], model=HAIKU, effort=raw)
    assert argv[argv.index("--effort") + 1] == "low" and FLAG in argv and "off" not in argv


def test_driver_keeps_legacy_empty_and_default_effort(_clean_env: None) -> None:
    for raw in ("", "default"):
        assert "--effort" not in ClaudeStreamJsonDriver().build_zero_canon_argv(["claude"], model=HAIKU, effort=raw)


@pytest.mark.parametrize("raw", ["off", "none"])
def test_standby_default_argv_normalizes_off(raw: str, _clean_env: None) -> None:
    argv = _default_argv("claude", ProfileKey("claude-p-bridge", HAIKU, raw, "zero-canon", "d", "workspace"))
    assert argv[argv.index("--effort") + 1] == "low" and FLAG in argv and "off" not in argv


def test_recompiled_fleet_haiku_primary_opencode_go_claude_with_failover() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    models = {m["id"]: m for m in fleet["models"]}
    haiku = models[HAIKU]
    routes = {r["route_id"]: (r["weight"], r["priority"]) for r in haiku["routing"]["routes"]}
    assert haiku["backend"] == "opencode-go-claude" and "off" in haiku["efforts"] and haiku["context_window"] == 1_000_000
    assert routes == {"opencode-go-claude": (100, 10), "claude-p": (0, 15), "openkodo": (0, 20)}
    for mid in ("claude-sonnet-5-5", "claude-opus-5-5"):
        assert models[mid]["backend"] == "claude-p"
        assert {r["route_id"]: (r["weight"], r["priority"]) for r in models[mid]["routing"]["routes"]}["agy"] == (0, 20)


def test_routing_weights_status_haiku_opencode_go_claude_share_100() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "catalog.lock.json").read_text(encoding="utf-8"))
    view = build_catalog_routing_view(fleet, doc=None, lock_data=lock)
    routes = {r["backend"]: r for r in view["models"][HAIKU]["routes"]}
    assert routes["opencode-go-claude"]["share_pct"] == 100.0 and routes["claude-p"]["share_pct"] == 0.0
