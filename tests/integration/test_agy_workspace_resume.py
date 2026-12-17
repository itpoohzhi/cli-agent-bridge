"""W15 OPEN-19/REQ-005: AGY generation-local sessions.json, pre-drain & clean resume.

Verifies that:
1. `sessions.json` remains strictly generation-local inside each generation's
   own `workspace/state/sessions.json` (never moved into `_shared`).
2. `pre_drain` drains real in-flight turns on the old generation over HTTP before
   `bootout`, and fails without `bootout` when an active turn exceeds the timeout.
3. The new generation starts cleanly with its own isolated `workspace/` and
   `clean_home`, persisting and resuming its own sessions without clobbering the
   old generation's `sessions.json`.
"""
from __future__ import annotations

import http.client
import importlib.util
from pathlib import Path
import plistlib
import stat
import sys
import threading
from typing import Any, Final, cast
from urllib.request import Request

import pytest

from core.bridge_env_schema import SHARED_ONLY_KEYS
from core.bridge_layout import default_profile_layout
from deploy.rollout_checks import pre_drain
from deploy.rollout_driver import Rollout
from deploy.rollout_model import AGY_PROFILE, RolloutError
from deploy.rollout_transaction import Config, open_local

REPO: Final[Path] = Path(__file__).resolve().parents[2]
KEY: Final[str] = "w15-agy-resume-secret"
BLUE_CID: Final[str] = "11111111-1111-4111-8111-111111111111"
GREEN_CID: Final[str] = "22222222-2222-4222-8222-222222222222"


def _load_agy_server(name: str, monkeypatch: pytest.MonkeyPatch, workspace: Path, clean_home: Path) -> Any:
    monkeypatch.setenv("AGY_BRIDGE_KEY", KEY)
    monkeypatch.setenv("AGY_BRIDGE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGY_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGY_BRIDGE_CLEAN_HOME", str(clean_home))
    monkeypatch.delenv("AGY_BRIDGE_SESSIONS_FILE", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location(name, REPO / "bridges" / "agy-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _make_rollout_prober(tmp_root: Path, opener: Any) -> Rollout:
    dummy = tmp_root / "unused"
    cfg = Config(
        dummy, dummy, dummy, dummy, tmp_root, "gui/test", AGY_PROFILE.public_port,
        2.0, 0.01, 65536, profile=AGY_PROFILE, pre_drain_timeout_s=2.0,
    )
    return Rollout(cfg, runner=lambda _argv, _t: "", opener=opener)


def _http_status(port: int, method: str, path: str) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(method, path, body=b"{}" if method == "POST" else None, headers={"Authorization": f"Bearer {KEY}"})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def test_agy_template_and_layout_keep_sessions_generation_local(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    layout = default_profile_layout("agy", shared_root=str(root / "_shared"), blue_root=str(root / "blue"), green_root=str(root / "green"))
    assert "AGY_BRIDGE_SESSIONS_FILE" not in SHARED_ONLY_KEYS
    assert Path(layout.blue_workspace) != Path(layout.green_workspace)
    assert not Path(layout.blue_workspace).is_relative_to(Path(layout.shared_root))
    assert not Path(layout.green_workspace).is_relative_to(Path(layout.shared_root))

    template = REPO / "deploy" / "launchd" / "com.user.dsh-agy-generation.plist.in"
    plist_data = cast(dict[str, Any], plistlib.loads(template.read_bytes()))
    env = cast(dict[str, str], plist_data["EnvironmentVariables"])
    assert "AGY_BRIDGE_SESSIONS_FILE" not in env
    assert env["AGY_BRIDGE_WORKSPACE"] == "@WORKSPACE_DIR@"
    assert env["AGY_BRIDGE_CLEAN_HOME"] == "@CLEAN_HOME_DIR@"


def test_agy_pre_drain_before_bootout_and_isolated_workspace_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    shared_dir = root / "_shared"
    blue_ws, blue_home = root / "blue" / "workspace", root / "blue" / "clean-home"
    green_ws, green_home = root / "green" / "workspace", root / "green" / "clean-home"
    for directory in (shared_dir, blue_ws, blue_home, green_ws, green_home):
        directory.mkdir(parents=True, exist_ok=True)

    old_mod = _load_agy_server("agy_resume_blue", monkeypatch, blue_ws, blue_home)
    new_mod: Any = None
    reloaded_green: Any = None
    httpd: Any = None
    server_thread: threading.Thread | None = None
    release_inflight, inflight_entered = threading.Event(), threading.Event()
    events: list[str] = []

    try:
        assert old_mod._sessions_file_path() == blue_ws / "state" / "sessions.json"
        assert old_mod.CLEAN_HOME_DIR == blue_home
        assert old_mod._verify_clean_home_root(old_mod.CLEAN_HOME_DIR) == blue_home
        assert old_mod._load_persisted_sessions() == 0

        blue_key = ("chat-blue-1", "gemini-3-pro", str(blue_ws), "default")
        old_mod._session_commit(blue_key, BLUE_CID, hist_len=2)
        blue_sessions = blue_ws / "state" / "sessions.json"
        assert blue_sessions.is_file() and stat.S_IMODE(blue_sessions.stat().st_mode) == 0o600
        blue_snapshot = blue_sessions.read_bytes()
        assert BLUE_CID in blue_snapshot.decode("utf-8")
        assert list(shared_dir.rglob("sessions.json")) == []

        life = old_mod._LIFECYCLE
        httpd = old_mod.Server(("127.0.0.1", 0), old_mod.Handler)
        old_port = int(httpd.server_address[1])
        server_thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True)
        server_thread.start()

        def inflight_turn() -> None:
            with life.track_turn("/v1/chat/completions") as rejection:
                assert rejection is None
                inflight_entered.set()
                release_inflight.wait(timeout=5.0)
            events.append("inflight_finished")

        turn_thread = threading.Thread(target=inflight_turn, daemon=True)
        turn_thread.start()
        assert inflight_entered.wait(timeout=5.0)
        observed_active_poll = {"seen": False}

        def recording_opener(request: Request, timeout: float) -> Any:
            method = request.get_method()
            events.append(f"http:{method}:{request.selector}")
            response = open_local(request, timeout)
            if method == "GET" and request.selector == "/v1/drain" and not observed_active_poll["seen"]:
                observed_active_poll["seen"] = True
                assert _http_status(old_port, "POST", "/v1/chat/completions") == 503
                release_inflight.set()
            return response

        prober = _make_rollout_prober(root, recording_opener)
        pre_drain(prober, old_port, "/v1/drain", KEY, request_s=2.0, total_s=3.0, poll_s=0.01)
        events.append("pre_drain_done")
        turn_thread.join(timeout=5.0)
        assert not turn_thread.is_alive()
        events.append("bootout")

        assert observed_active_poll["seen"] is True and events[0] == "http:POST:/v1/drain"
        assert events.index("inflight_finished") < events.index("pre_drain_done") < events.index("bootout")
        assert life.drain_completed.is_set() and life.active_count() == 0

        new_mod = _load_agy_server("agy_resume_green", monkeypatch, green_ws, green_home)
        assert (new_mod.WORKSPACE, new_mod.CLEAN_HOME_DIR) == (green_ws, green_home)
        assert new_mod.WORKSPACE != old_mod.WORKSPACE and new_mod.CLEAN_HOME_DIR != old_mod.CLEAN_HOME_DIR
        assert new_mod._verify_clean_home_root(new_mod.CLEAN_HOME_DIR) == green_home
        assert new_mod._sessions_file_path() == green_ws / "state" / "sessions.json"
        assert new_mod._load_persisted_sessions() == 0

        green_key = ("chat-green-1", "gemini-3-pro", str(green_ws), "default")
        new_mod._session_commit(green_key, GREEN_CID, hist_len=1)
        green_sessions = green_ws / "state" / "sessions.json"
        assert green_sessions.is_file() and GREEN_CID in green_sessions.read_text(encoding="utf-8")
        assert BLUE_CID not in green_sessions.read_text(encoding="utf-8")
        assert blue_sessions.read_bytes() == blue_snapshot
        assert list(shared_dir.rglob("sessions.json")) == []

        reloaded_green = _load_agy_server("agy_resume_green_reload", monkeypatch, green_ws, green_home)
        assert reloaded_green._load_persisted_sessions() == 1
        assert reloaded_green._session_cid(green_key) == GREEN_CID and reloaded_green._session_cid(blue_key) == ""
        assert blue_sessions.read_bytes() == blue_snapshot
    finally:
        release_inflight.set()
        if httpd is not None:
            if old_mod._LIFECYCLE.is_draining():
                old_mod._LIFECYCLE.drain_completed.wait(5)
            httpd.shutdown()
            if server_thread is not None:
                server_thread.join(5)
            httpd.server_close()
        old_mod._LIFECYCLE.reset()
        for mod in (old_mod, new_mod, reloaded_green):
            if mod is not None:
                mod._lifecycle_cleanup()


def test_pre_drain_timeout_blocks_bootout_while_inflight_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    blue_ws, blue_home = root / "blue" / "workspace", root / "blue" / "clean-home"
    blue_ws.mkdir(parents=True, exist_ok=True)
    blue_home.mkdir(parents=True, exist_ok=True)
    old_mod = _load_agy_server("agy_resume_timeout", monkeypatch, blue_ws, blue_home)
    life = old_mod._LIFECYCLE
    httpd = old_mod.Server(("127.0.0.1", 0), old_mod.Handler)
    server_thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True)
    server_thread.start()
    bootout_called = False
    try:
        with life.track_turn("/v1/chat/completions") as rejection:
            assert rejection is None
            prober = _make_rollout_prober(root, open_local)
            with pytest.raises(RolloutError, match="pre-drain timeout"):
                pre_drain(prober, int(httpd.server_address[1]), "/v1/drain", KEY, request_s=1.0, total_s=0.08, poll_s=0.01)
                bootout_called = True
        assert bootout_called is False
    finally:
        if life.is_draining():
            life.drain_completed.wait(5)
        httpd.shutdown()
        server_thread.join(5)
        httpd.server_close()
        life.reset()
        old_mod._lifecycle_cleanup()
