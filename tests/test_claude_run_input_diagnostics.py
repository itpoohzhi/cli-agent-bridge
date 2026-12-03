"""RED-тесты T-06 (AD-006, VER-006): диагностика ввода/вывода дочернего `claude -p`.

Контракт helper-модуля `bridges/claude-p-bridge/run_input_diagnostics.py` и его
подключение к `Run` в `bridges/claude-p-bridge/server.py`. Директория моста
содержит дефисы, поэтому модуль грузится по пути файла.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridges" / "claude-p-bridge"
HELPER_PATH = BRIDGE_DIR / "run_input_diagnostics.py"
SERVER_PATH = BRIDGE_DIR / "server.py"
PUBLIC_FUNCTIONS = (
    "create_run_input_tracker",
    "feed_prompt_with_diagnostics",
    "finalize_run_diagnostics",
)
FORBIDDEN_KEYS = ("raw_tail", "raw_stderr", "prompt", "stdin_payload")
PROMPT_BODY = "SENSITIVE_USER_PROMPT_BODY"
SECRET_STDERR = (
    "fatal: Bearer tok_secret_123\n"
    "ANTHROPIC_API_KEY=sk-ant-secret\n"
    "proxy https://u:p@host/path\n"
    f"echo {PROMPT_BODY}\n"
)
SECRET_MARKERS = ("tok_secret_123", "sk-ant-secret", "u:p@", PROMPT_BODY)


def _load_helper() -> ModuleType:
    """Загрузить helper-модуль по пути файла; отсутствие модуля = RED."""
    assert HELPER_PATH.is_file(), f"отсутствует модуль {HELPER_PATH.relative_to(ROOT)}"
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("run_input_diagnostics_under_test", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStdin:
    """stdin дочернего процесса: пишет в память, может бросать заданную ошибку."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.error is not None:
            raise self.error
        self.written.extend(data)
        return len(data)

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    def __init__(self, stdin: _FakeStdin) -> None:
        self.stdin = stdin


def _tracker(module: ModuleType, prompt: str = PROMPT_BODY, emit_fn=None):
    return module.create_run_input_tracker(prompt, emit_fn=emit_fn, env={})


def test_helper_module_exposes_public_contract() -> None:
    module = _load_helper()
    for name in PUBLIC_FUNCTIONS:
        assert callable(getattr(module, name, None)), f"нет публичной функции {name}"


def test_create_tracker_has_failure_tracker_surface() -> None:
    module = _load_helper()
    tracker = _tracker(module)
    for attr in ("mark_input_accepted", "mark_stdin_write_error", "emit_failure"):
        assert callable(getattr(tracker, attr, None)), f"у трекера нет {attr}"
    assert hasattr(tracker, "stderr_collector")
    assert tracker.output_seen is False
    assert tracker.accepted_input is False


def test_feed_writes_utf8_prompt_closes_stdin_and_marks_accepted() -> None:
    module = _load_helper()
    tracker = _tracker(module, prompt="привет, мир")
    stdin = _FakeStdin()
    module.feed_prompt_with_diagnostics(_FakeProc(stdin), "привет, мир", tracker)
    assert bytes(stdin.written) == "привет, мир".encode("utf-8")
    assert stdin.closed is True
    assert tracker.accepted_input is True
    assert not tracker.stdin_write_error


@pytest.mark.parametrize("error", [BrokenPipeError("pipe"), OSError("io")])
def test_feed_swallows_stdin_errors_and_marks_write_error(error: OSError) -> None:
    module = _load_helper()
    tracker = _tracker(module)
    module.feed_prompt_with_diagnostics(_FakeProc(_FakeStdin(error)), PROMPT_BODY, tracker)
    assert tracker.stdin_write_error
    assert tracker.accepted_input is False


def test_finalize_returns_none_on_clean_exit_with_output() -> None:
    module = _load_helper()
    emitted: list[dict[str, object]] = []
    tracker = _tracker(module, emit_fn=emitted.append)
    module.feed_prompt_with_diagnostics(_FakeProc(_FakeStdin()), PROMPT_BODY, tracker)
    tracker.mark_output_seen()
    assert module.finalize_run_diagnostics(tracker, exit_code=0) is None
    assert emitted == []


def test_finalize_reports_stdin_write_error_event() -> None:
    module = _load_helper()
    tracker = _tracker(module)
    module.feed_prompt_with_diagnostics(
        _FakeProc(_FakeStdin(BrokenPipeError("pipe"))), PROMPT_BODY, tracker
    )
    assert tracker.stdin_write_error
    payload = module.finalize_run_diagnostics(tracker, exit_code=None, reason="stdin_write_error")
    assert payload is not None
    assert payload["event"] == "stdin_write_error"


def test_finalize_reports_child_exited_before_output() -> None:
    module = _load_helper()
    emitted: list[dict[str, object]] = []
    tracker = _tracker(module, emit_fn=emitted.append)
    module.feed_prompt_with_diagnostics(_FakeProc(_FakeStdin()), PROMPT_BODY, tracker)
    assert tracker.output_seen is False
    payload = module.finalize_run_diagnostics(tracker, exit_code=1, stderr_text="boom\n")
    assert payload is not None
    assert payload["event"] == "child_exited_before_output"
    assert payload["exit_code"] == 1
    assert emitted == [payload]


def test_finalize_redacts_secrets_and_prompt_and_has_no_forbidden_keys() -> None:
    module = _load_helper()
    tracker = _tracker(module)
    module.feed_prompt_with_diagnostics(_FakeProc(_FakeStdin()), PROMPT_BODY, tracker)
    payload = module.finalize_run_diagnostics(
        tracker, exit_code=1, stderr_text=SECRET_STDERR, reason=f"failed {PROMPT_BODY}"
    )
    assert payload is not None
    tail = str(payload["stderr_tail"])
    for marker in SECRET_MARKERS:
        assert marker not in tail, f"утечка в stderr_tail: {marker}"
    assert PROMPT_BODY not in str(payload["reason"])
    for key in FORBIDDEN_KEYS:
        assert key not in payload, f"запрещённый ключ в payload: {key}"


def test_server_run_is_wired_to_helper_module() -> None:
    assert SERVER_PATH.is_file()
    source = SERVER_PATH.read_text(encoding="utf-8")
    assert "run_input_diagnostics" in source, "server.py не импортирует run_input_diagnostics"
    for name in PUBLIC_FUNCTIONS:
        assert name in source, f"server.py не использует {name}"
