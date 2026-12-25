from __future__ import annotations

import io
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from core.agy_clean_home import AgyIsolationError
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.backend_adapter import TurnContext, TurnResult
from core.turn_dispatch import _format_turn_output  # pyright: ignore[reportPrivateUsage]
from core.zc_http_barrier import emit_nonstream_headers


class FakeStdin:
    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeProc:
    pid: int = 2**31 - 1
    returncode: int = 0
    stderr: None = None

    def __init__(self) -> None:
        read_fd, write_fd = os.pipe()
        self.stdout: io.FileIO = io.FileIO(read_fd, "r")
        self.stdin: FakeStdin = FakeStdin()
        try:
            with io.FileIO(write_fd, "w") as writer:
                frame = {"type": "result", "event": "result", "result": "PONG"}
                _ = writer.write((json.dumps(frame) + "\n").encode())
        except BaseException:
            self.stdout.close()
            raise

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        return None

    def terminate(self) -> None:
        return None


class SpawnSpy:
    def __init__(self) -> None:
        self.calls: int = 0
        self.argv: list[str] = []
        self.env: dict[str, str] = {}
        self.cwd: str = ""
        self.cwd_entries: list[str] = []
        self.home_existed: bool = False
        self.xdg_existed: bool = False
        self.procs: list[FakeProc] = []

    def __call__(self, argv: list[str], **kwargs: object) -> FakeProc:
        self.calls += 1
        self.argv = list(argv)
        self.env = dict(cast("dict[str, str]", kwargs["env"]))
        self.cwd = str(kwargs["cwd"])
        self.cwd_entries = [entry.name for entry in Path(self.cwd).iterdir()]
        self.home_existed = Path(self.env["HOME"]).is_dir()
        self.xdg_existed = Path(self.env["XDG_CONFIG_HOME"]).is_dir()
        proc = FakeProc()
        self.procs.append(proc)
        return proc

    def close(self) -> None:
        for proc in self.procs:
            proc.stdin.close()
            proc.stdout.close()


class FakeHandler:
    def __init__(self) -> None:
        self._review_profile: str = "Zero-Canon"
        self._response_status: int = 0
        self.statuses: list[int] = []
        self.headers: dict[str, str] = {}
        self.wfile: io.BytesIO = io.BytesIO()
        self.close_connection: bool = False

    def _telemetry_note(self, _length: int, *, first_byte: bool = False) -> None:
        del first_byte

    def send_response(self, code: int, *_args: object) -> None:
        self.statuses.append(int(code))

    def send_header(self, name: str, value: str) -> None:
        self.headers[name] = value

    def end_headers(self) -> None:
        return None


def _ignore(*_args: object) -> None:
    return None


def _scrub(env: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if "KEY" not in key}


@pytest.fixture(autouse=True)
def _sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source_home = tmp_path / "source_home"
    source_home.mkdir()
    client_cwd = tmp_path / "client_cwd"
    client_cwd.mkdir()
    _ = (client_cwd / "AGENTS.md").write_text("canon", encoding="utf-8")
    for relpath in AGY_ZC_AUTH_RELPATHS:
        auth_file = source_home / relpath
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        _ = auth_file.write_text(json.dumps({"token": "test-token"}), encoding="utf-8")
    egress_bin = source_home / ".config" / "antigravity-egress" / "bin" / "agy-egress-env"
    egress_bin.parent.mkdir(parents=True, exist_ok=True)
    _ = egress_bin.write_text(
        "#!/bin/sh\n"
        'echo \'{"front_host":"127.0.0.1","front_port":20920,"georouter_host":"127.0.0.1",'
        '"georouter_port":20921,"proxy_url":"http://127.0.0.1:20920",'
        '"front_alive":true,"georouter_alive":true}\'\n',
        encoding="utf-8",
    )
    egress_bin.chmod(0o755)
    monkeypatch.setenv("HOME", str(source_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(source_home / ".config"))
    monkeypatch.delenv("AGY_EGRESS_ENV_BIN", raising=False)
    monkeypatch.delenv("AGY_REAL_HOME", raising=False)
    monkeypatch.setattr(os, "kill", _ignore)
    monkeypatch.setattr(os, "killpg", _ignore)


def _run(tmp_path: Path, spy: SpawnSpy, *, stream: bool, zc: bool, profile: str) -> Any:
    snap = AgyConfigSnapshot(
        revision=1,
        dynamic_config_path=tmp_path / "dyn.json",
        p12_flags_path=None,
        zero_canon_enabled=zc,
    )
    resolver = SimpleNamespace(snapshot=lambda: snap, scrubbed_child_env=_scrub)
    state = AgyAdapterState(str(uuid.uuid4()), tmp_path / "ns")
    try:
        runtime = AgyRuntime(
            state, cast("Any", resolver), launcher_path="agy", spawn_fn=cast("Any", spy)
        )
        ctx = TurnContext(
            model="gemini-4-neon",
            effort="high",
            prompt="PING",
            backend="agy",
            cwd=str(tmp_path / "client_cwd"),
            stream=stream,
            fwd_env={"HOME": "/evil/home", "XDG_CONFIG_HOME": "/evil/xdg"},
            resident_identity=cast("Any", SimpleNamespace(review_profile=profile)),
        )
        return runtime.execute_turn(ctx, None)
    finally:
        try:
            state.close()
        finally:
            spy.close()


def _format(result: Any) -> dict[str, object]:
    return cast("dict[str, object]", _format_turn_output(result, "agy"))


def _emit(handler: FakeHandler, out: dict[str, object]) -> bool:
    return emit_nonstream_headers(handler, 19, [], ("standard", None), out, backend="agy")


def _assert_refused(handler: FakeHandler) -> dict[str, object]:
    assert handler.statuses == [502]
    assert handler._response_status == 502
    body = handler.wfile.getvalue()
    assert int(handler.headers["Content-Length"]) == len(body)
    payload = cast("dict[str, object]", json.loads(body))
    error = cast("dict[str, object]", payload["error"])
    assert error["code"] == "zero_canon_attestation_failed"
    return error


@pytest.mark.parametrize("stream", [False, True])
def test_zero_canon_isolates_turn(tmp_path: Path, stream: bool) -> None:
    spy = SpawnSpy()
    result = _run(tmp_path, spy, stream=stream, zc=True, profile="Zero-Canon")

    assert spy.calls == 1
    assert "--disable-slash-commands" in spy.argv
    assert "--settings" in spy.argv
    assert spy.argv[spy.argv.index("--settings") + 1] == "{}"
    assert spy.home_existed is True
    assert spy.xdg_existed is True
    home = Path(spy.env["HOME"])
    xdg = Path(spy.env["XDG_CONFIG_HOME"])
    cwd = Path(spy.cwd)
    assert home.is_absolute()
    assert xdg.is_absolute()
    assert cwd.is_absolute()
    assert home not in (tmp_path / "source_home", Path("/evil/home"))
    assert xdg not in (tmp_path / "source_home" / ".config", Path("/evil/xdg"))
    assert cwd != tmp_path / "client_cwd"
    assert spy.cwd_entries == []
    assert not home.exists()
    assert not xdg.exists()
    assert not cwd.exists()
    assert (tmp_path / "client_cwd" / "AGENTS.md").read_text(encoding="utf-8") == "canon"
    assert result.zero_canon_clean_home is True
    assert result.text == "PONG"

    out = _format(result)
    assert out["zero_canon_clean_home"] is True
    handler = FakeHandler()
    assert _emit(handler, out) is True
    assert handler.statuses == [200]
    assert handler._response_status == 200


@pytest.mark.parametrize("stream", [False, True])
def test_zero_canon_disabled_refuses_before_spawn(tmp_path: Path, stream: bool) -> None:
    spy = SpawnSpy()
    with pytest.raises(AgyIsolationError) as caught:
        _ = _run(tmp_path, spy, stream=stream, zc=False, profile="Zero-Canon")
    assert caught.value.http_status == 503
    assert spy.calls == 0


def test_standard_profile_has_no_zero_canon_attestation(tmp_path: Path) -> None:
    spy = SpawnSpy()
    result = _run(tmp_path, spy, stream=False, zc=True, profile="standard")

    assert spy.calls == 1
    assert result.zero_canon_clean_home is False
    assert spy.cwd == str(tmp_path / "client_cwd")
    out = _format(result)
    assert out["zero_canon_clean_home"] is False
    handler = FakeHandler()
    assert _emit(handler, out) is False
    _ = _assert_refused(handler)


def test_nonstream_zero_canon_forbids_tool_calls(tmp_path: Path) -> None:
    spy = SpawnSpy()
    result = _run(tmp_path, spy, stream=False, zc=True, profile="Zero-Canon")
    assert result.zero_canon_clean_home is True
    assert result.text == "PONG"
    out = _format(result)
    out["tool_calls"] = [
        {
            "id": "call_test",
            "type": "function",
            "function": {"name": "test_tool", "arguments": "{}"},
        }
    ]
    handler = FakeHandler()
    assert _emit(handler, out) is False
    error = _assert_refused(handler)
    assert "zero_canon_tool_calls_forbidden" in str(error["message"])


def test_default_turn_result_keeps_non_agy_clean_home_unflagged() -> None:
    out = _format_turn_output(TurnResult(), "stdio_resident")
    assert "zero_canon_clean_home" not in out
    handler = FakeHandler()
    assert emit_nonstream_headers(handler, 19, [], ("standard", None), out, backend="muse") is True
    assert handler.statuses == [200]
