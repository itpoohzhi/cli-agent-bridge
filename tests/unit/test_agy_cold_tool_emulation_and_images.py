"""AGY cold-lane: эмуляция инструментов и staging изображений."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from adapters import agy_runtime
from adapters.agy_config import AgyConfigResolver
from adapters.agy_state import AgyAdapterState
from core.backend_adapter import BackendProtocolError, StreamSink, TurnContext, TurnResult
from core.backend_routing_models import TurnEvent

OPEN = "<" + "tool_call>"
CLOSE = "</" + "tool_call>"
BODY = '{"name": "terminal", "arguments": {"command": "echo hi"}}'
SCHEMAS: dict[str, object] = {
    "terminal": {
        "type": "function",
        "function": {
            "name": "terminal",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
}


class _FakeDriver:
    def __init__(self, _resident: object) -> None:
        pass

    def build_argv(self, base: list[str], _options: object) -> list[str]:
        return base

    def encode_turn(self, prompt: str) -> bytes:
        return prompt.encode()

    def decode_line(self, line: str) -> SimpleNamespace:
        raw = cast("dict[str, object]", json.loads(line))
        return SimpleNamespace(
            text=raw.get("text", ""), reasoning=raw.get("reasoning", ""),
            tool_calls=raw.get("tool_calls", []), usage=None, error=None,
            is_terminal=raw.get("terminal", False),
        )


class _PassReconciler:
    def __init__(self, *, enabled: bool) -> None:
        self.enabled: bool = enabled

    def apply(self, chunk: object) -> object:
        return chunk


class _FakeProcess:
    def __init__(self, payload: bytes) -> None:
        read_fd, write_fd = os.pipe()
        _ = os.write(write_fd, payload)
        os.close(write_fd)
        self.pid: int = 2**30
        self.stdin: io.BytesIO = io.BytesIO()
        self.stdout: io.FileIO = io.FileIO(read_fd, "rb")
        self.stderr: None = None

    def wait(self, timeout: float | None = None) -> int:
        _ = timeout
        return 0


def _fake_plan(prompt: str, **_kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(frames=(prompt.encode(),), synthetic_count=0, chunk_count=1)


def _no_kill(_pgid: int, _sig: int) -> None:
    return None


def _runtime(
    root: Path, spawn: Callable[..., subprocess.Popen[bytes]], max_tool_calls: int = 0
) -> agy_runtime.AgyRuntime:
    snap = SimpleNamespace(
        max_concurrent=1, image_fallback_enabled=True, resident=None, lossless=None,
        chunk_framing_enabled=False, tool_call_cap_cutoff_enabled=max_tool_calls > 0,
        max_tool_calls=max_tool_calls,
        timeout_s=5, first_token_timeout_s=5.0, ext_idle_timeout_s=5.0,
        ext_max_timeout_s=10.0, keepalive_s=1.0,
    )
    state = SimpleNamespace(
        namespace_dir=root,
        admission=SimpleNamespace(try_admit=lambda *_: True, release_turn=lambda *_: None),
        hygiene_images=SimpleNamespace(active_img_dirs=set[str]()),
        supervisor_lossless=SimpleNamespace(supervisor_pgids=set[int]()),
    )
    resolver = SimpleNamespace(snapshot=lambda: snap, scrubbed_child_env=lambda _env: {})
    return agy_runtime.AgyRuntime(
        cast("AgyAdapterState", cast("object", state)),
        cast("AgyConfigResolver", cast("object", resolver)),
        spawn_fn=spawn,
    )


def _run(
    monkeypatch: pytest.MonkeyPatch, root: Path, steps: list[dict[str, object]], *,
    emulate: bool = True, images: tuple[object, ...] = (), accept: bool = True,
    on_spawn: Callable[[str | None], None] | None = None,
    plan: Callable[..., SimpleNamespace] = _fake_plan, max_tool_calls: int = 0,
) -> tuple[TurnResult, list[tuple[str, str]]]:
    monkeypatch.setattr(agy_runtime, "AgyStreamJsonDriver", _FakeDriver)
    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", plan)
    monkeypatch.setattr(agy_runtime, "TerminalTextReconciler", _PassReconciler)
    monkeypatch.setattr(os, "killpg", _no_kill)
    payload = b"".join(json.dumps(step).encode() + b"\n" for step in steps)
    written: list[tuple[str, str]] = []

    def writer(kind: str, value: str) -> bool:
        written.append((kind, value))
        return accept

    def spawn(_cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        if on_spawn is not None:
            on_spawn(cast("str | None", kwargs["cwd"]))
        return cast("subprocess.Popen[bytes]", cast("object", _FakeProcess(payload)))

    ctx = SimpleNamespace(
        prompt="hi", images=images, emulate_tools=emulate, tool_schemas=SCHEMAS,
        tool_choice=None, on_activity=None, cwd=None, fwd_env=None, target_model="",
        model="m", effort=None, conversation_id=None,
    )
    result = _runtime(root, spawn, max_tool_calls).execute_turn(
        cast("TurnContext", cast("object", ctx)), cast("StreamSink", writer)
    )
    return result, written


def _content(written: list[tuple[str, str]]) -> str:
    return "".join(value for kind, value in written if kind == "content")


def test_emulated_tool_call_never_reaches_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    steps: list[dict[str, object]] = [
        {"text": OPEN[:5]},
        {"text": OPEN[5:] + BODY[:20]},
        {"text": BODY[20:] + CLOSE},
        {"terminal": True},
    ]
    result, written = _run(monkeypatch, tmp_path, steps)
    assert _content(written) == ""
    assert [call.function.name for call in result.tool_calls] == ["terminal"]
    assert result.events == (TurnEvent("tool_call", result.tool_calls[0]),)


@pytest.mark.parametrize("max_tool_calls", [0, 1])
def test_unclosed_tool_call_invalidates_turn_without_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_tool_calls: int
) -> None:
    steps: list[dict[str, object]] = [{"text": OPEN}, {"text": BODY[:20]}, {"terminal": True}]
    result, written = _run(monkeypatch, tmp_path, steps, max_tool_calls=max_tool_calls)
    assert all(OPEN not in value for _, value in written)
    assert (result.state, result.rc) == ("live_invalidated", 1)
    assert not result.tool_calls


@pytest.mark.parametrize("emulate", [True, False])
def test_structural_tool_calls_are_not_written_to_sse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, emulate: bool
) -> None:
    call = {"name": "terminal", "arguments": {"command": "echo hi"}}
    steps: list[dict[str, object]] = [{"tool_calls": [call]}, {"terminal": True}]
    result, written = _run(monkeypatch, tmp_path, steps, emulate=emulate)
    assert all(kind != "tool_calls" and "echo hi" not in value for kind, value in written)
    if emulate:
        assert [item.function.name for item in result.tool_calls] == ["terminal"]


def test_plain_turn_events_match_live_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    steps: list[dict[str, object]] = [
        {"reasoning": "think"},
        {"text": "hello"},
        {"terminal": True},
    ]
    result, written = _run(monkeypatch, tmp_path, steps, emulate=False)
    assert written == [("reasoning_content", "think"), ("content", "hello")]
    assert result.events == (TurnEvent("reasoning", "think"), TurnEvent("content", "hello"))


def test_emulated_disconnect_keeps_protocol_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    steps: list[dict[str, object]] = [{"text": "hello"}, {"terminal": True}]
    with pytest.raises(BackendProtocolError, match="client_disconnected"):
        _ = _run(monkeypatch, tmp_path, steps, accept=False)


def test_images_keep_safe_names_and_become_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, tuple[bytes, int]] = {}
    cwds: list[str] = []

    def inspect(cwd: str | None) -> None:
        assert cwd is not None
        cwds.append(cwd)
        for path in Path(cwd).iterdir():
            seen[path.name] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))

    images = (
        SimpleNamespace(name="img-1.png", mime="image/png", data=b"PNGDATA"),
        SimpleNamespace(name="../../evil.png", mime="image/png", data=b"EVIL"),
    )
    _ = _run(monkeypatch, tmp_path, [{"terminal": True}], images=images, on_spawn=inspect)
    assert seen == {"img-1.png": (b"PNGDATA", 0o600), "evil.png": (b"EVIL", 0o600)}
    assert Path(cwds[0]).parent == tmp_path / "img"


def _stage(
    monkeypatch: pytest.MonkeyPatch, root: Path, names: tuple[str, ...],
    plan: Callable[..., SimpleNamespace] = _fake_plan,
) -> tuple[str, dict[str, bytes]]:
    cwds: list[str] = []
    files: dict[str, bytes] = {}

    def inspect(cwd: str | None) -> None:
        assert cwd is not None
        cwds.append(cwd)
        files.update((path.name, path.read_bytes()) for path in Path(cwd).iterdir())

    images = tuple(
        SimpleNamespace(name=name, mime="image/png", data=str(index).encode())
        for index, name in enumerate(names)
    )
    _ = _run(monkeypatch, root, [{"terminal": True}], images=images, on_spawn=inspect, plan=plan)
    return cwds[0], files


def test_non_image_names_become_neutral_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, files = _stage(monkeypatch, tmp_path, ("AGENTS.md", "GEMINI.md", "shell.sh", "noext"))
    assert sorted(files) == [f"image-{index}.bin" for index in range(4)]


def test_image_suffix_uses_last_extension_case_insensitively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, files = _stage(monkeypatch, tmp_path, ("SHOT.PNG", "shell.sh.png", "AGENTS.png.md"))
    assert files == {"SHOT.PNG": b"0", "shell.sh.png": b"1", "image-2.bin": b"2"}


def test_duplicate_image_names_stay_distinct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, files = _stage(monkeypatch, tmp_path, ("img-1.png", "img-1.png"))
    assert files == {"img-1.png": b"0", "image-1-img-1.png": b"1"}


def test_prompt_frame_carries_absolute_image_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prompts: list[str] = []

    def capture(prompt: str, **kwargs: object) -> SimpleNamespace:
        prompts.append(prompt)
        return _fake_plan(prompt, **kwargs)

    cwd, _ = _stage(monkeypatch, tmp_path, ("img-1.png",), plan=capture)
    path = Path(cwd) / "img-1.png"
    assert path.is_absolute()
    assert prompts == [
        f"hi\n\nOpen the attached image file(s) using these exact absolute paths:\n{path}"
    ]
