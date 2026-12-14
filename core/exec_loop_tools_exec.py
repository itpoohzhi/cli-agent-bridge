"""Исполнение инструментов в пределах рабочей директории запроса."""

# pyright: strict

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import tempfile
import threading
import time
from typing import Final, cast, final

from core.exec_loop_policy import (is_tool_allowed, resolve_effective_tool_timeout, truncate_tool_output, validate_lexical_subpath)
from core.exec_loop_tools_schema import (TOOL_APPLY_PATCH, TOOL_BASH, TOOL_LIST_DIR, TOOL_READ_FILE, TOOL_WRITE_FILE, parse_tool_arguments)
from core.exec_loop_types import (
    ERR_EXEC_LOOP_CANCELLED, ERR_EXEC_LOOP_MALFORMED_TOOL, ERR_EXEC_LOOP_TOOL_FORBIDDEN,
    CancelCheckFn, ExecLoopContext, ToolCallRequest, ToolExecutionResult)

SAFE_CHILD_ENV_KEYS: Final[frozenset[str]] = frozenset({
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "USER", "SHELL", "VIRTUAL_ENV",
    "UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON_PREFERENCE", "PYTHONPATH",
})
DEFAULT_LIST_MAX_ENTRIES: Final[int] = 200
TERMINATE_GRACE_S: Final[float] = 2.0
POLL_SLICE_S: Final[float] = 0.1
MAX_READ_FILE_BYTES: Final[int] = 16 * 1024 * 1024


def build_sanitized_child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Передать только разрешённые переменные окружения без секретов шлюза."""
    source = os.environ if environ is None else environ
    result = {key: value for key, value in source.items() if key in SAFE_CHILD_ENV_KEYS}
    _ = result.setdefault("PATH", "/usr/bin:/bin")
    return result


def resolve_confined_path(
    raw_path: str, ctx: ExecLoopContext, *, allow_missing_leaf: bool = False,
) -> Path:
    """Проверить лексический путь, реальные границы и чувствительные корни."""
    if not ctx.canonical_cwd or not os.path.isabs(ctx.canonical_cwd):
        raise ValueError("invalid_cwd")
    if error := validate_lexical_subpath(raw_path):
        raise ValueError(error)
    cwd = os.path.realpath(ctx.canonical_cwd)
    path = Path(cwd) / raw_path
    if allow_missing_leaf and os.path.islink(path):
        raise ValueError("path_outside_cwd")
    target = os.path.realpath(path)
    if os.path.commonpath((target, cwd)) != cwd:
        raise ValueError("path_outside_cwd")
    for root in ctx.sensitive_roots:
        sensitive = os.path.realpath(os.path.expanduser(root))
        checked = target
        if os.uname().sysname == "Darwin":
            checked, sensitive = checked.casefold(), sensitive.casefold()
        if os.path.commonpath((checked, sensitive)) in (checked, sensitive):
            raise ValueError("sensitive_path")
    return Path(target)


def _read_regular(path: Path) -> bytes:
    """Открыть обычный файл без следования ссылкам и блокировки на FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not_regular_file")
        if info.st_size > MAX_READ_FILE_BYTES:
            raise ValueError("file_too_large")
        raw = stream.read(MAX_READ_FILE_BYTES + 1)
        if len(raw) > MAX_READ_FILE_BYTES:
            raise ValueError("file_too_large")
        return raw


def _atomic_write(target: Path, content: str) -> None:
    """Заменить файл атомарно и убрать временный файл при отказе."""
    try:
        mode = stat.S_IMODE(os.lstat(target).st_mode)
    except FileNotFoundError:
        mode = 0o644
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            _ = stream.write(content.encode("utf-8"))
            stream.close()
            os.chmod(temporary, mode)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def _err(call: ToolCallRequest, message: str, code: str) -> ToolExecutionResult:
    """Вернуть отказ без исполнения инструмента."""
    return ToolExecutionResult(call.call_id, call.name, False, message, error_code=code)


@final
class ExecLoopToolRuntime:
    """Единственный владелец отмены и активной группы процессов."""

    def __init__(self, cancel_check: CancelCheckFn | None = None,
                 deadline_s: float | None = None) -> None:
        self._lock = threading.Lock()
        self._termination_lock = threading.Lock()
        self._active_pgid: int | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._closed: bool = False
        self._cancel_check: CancelCheckFn | None = cancel_check
        self._deadline_s: float | None = deadline_s

    def _cancelled(self) -> bool:
        """Проверить закрытие исполнителя и внешнюю отмену."""
        return self._closed or (self._cancel_check is not None and self._cancel_check())

    def execute(self, call: ToolCallRequest, ctx: ExecLoopContext) -> ToolExecutionResult:
        """Проверить политику, разобрать аргументы и выполнить известный инструмент."""
        if self._cancelled():
            return ToolExecutionResult(call.call_id, call.name, False, "cancelled",
                                       error_code=ERR_EXEC_LOOP_CANCELLED)
        if not is_tool_allowed(call.name, ctx):
            return ToolExecutionResult(call.call_id, call.name, False, "tool forbidden by profile",
                                       error_code=ERR_EXEC_LOOP_TOOL_FORBIDDEN)
        args, error = parse_tool_arguments(call.name, call.arguments_json,
                                          max_arg_bytes=ctx.limits.tool_output_max_bytes)
        if args is None:
            return ToolExecutionResult(call.call_id, call.name, False, error or "invalid arguments",
                                       error_code=ERR_EXEC_LOOP_MALFORMED_TOOL)
        try:
            if call.name == TOOL_READ_FILE:
                return self._exec_read_file(call, ctx, args)
            if call.name == TOOL_LIST_DIR:
                return self._exec_list_dir(call, ctx, args)
            if call.name == TOOL_WRITE_FILE:
                return self._exec_write_file(call, ctx, args)
            if call.name == TOOL_APPLY_PATCH:
                return self._exec_apply_patch(call, ctx, args)
            if call.name == TOOL_BASH:
                return self._exec_bash(call, ctx, args)
            raise ValueError("unknown_tool")
        except (OSError, ValueError, UnicodeError) as exc:
            return ToolExecutionResult(call.call_id, call.name, False, str(exc))

    def _result(self, call: ToolCallRequest, ctx: ExecLoopContext,
                raw: bytes) -> ToolExecutionResult:
        """Ограничить результат общим байтовым бюджетом."""
        text, truncated = truncate_tool_output(raw, ctx.limits.tool_output_max_bytes)
        return ToolExecutionResult(call.call_id, call.name, True, text, truncated)

    def _exec_read_file(self, call: ToolCallRequest, ctx: ExecLoopContext,
                        args: dict[str, object]) -> ToolExecutionResult:
        """Прочитать обычный файл с нумерацией строк от единицы."""
        path = resolve_confined_path(cast(str, args["path"]), ctx)
        raw = _read_regular(path)
        start, end = cast(int, args.get("start_line", 1)), cast(int | None, args.get("end_line"))
        if start < 1 or (end is not None and end < start):
            raise ValueError("invalid_line_range")
        return self._result(call, ctx, b"".join(raw.splitlines(keepends=True)[start - 1:end]))

    def _exec_list_dir(self, call: ToolCallRequest, ctx: ExecLoopContext,
                       args: dict[str, object]) -> ToolExecutionResult:
        """Выдать сортированный нерекурсивный список без обхода ссылок."""
        path = resolve_confined_path(cast(str, args.get("path", ".")), ctx)
        limit = min(cast(int, args.get("max_entries")) or DEFAULT_LIST_MAX_ENTRIES, 1000)
        if limit < 0:
            raise ValueError("invalid_max_entries")
        with os.scandir(path) as entries:
            names = sorted(entry.name + ("/" if entry.is_dir(follow_symlinks=False) else "")
                           for entry in entries)
        result = self._result(call, ctx, "\n".join(names[:limit]).encode("utf-8"))
        return ToolExecutionResult(call.call_id, call.name, True, result.output,
                                   result.truncated or len(names) > limit)

    def _exec_write_file(self, call: ToolCallRequest, ctx: ExecLoopContext,
                         args: dict[str, object]) -> ToolExecutionResult:
        """Атомарно записать файл внутри рабочей директории."""
        path = resolve_confined_path(cast(str, args["path"]), ctx, allow_missing_leaf=True)
        _atomic_write(path, cast(str, args["content"]))
        return self._result(call, ctx, b"ok")

    def _exec_apply_patch(self, call: ToolCallRequest, ctx: ExecLoopContext,
                          args: dict[str, object]) -> ToolExecutionResult:
        """Заменить проверенное вхождение текста атомарной записью."""
        path = resolve_confined_path(cast(str, args["path"]), ctx, allow_missing_leaf=True)
        original = _read_regular(path).decode("utf-8")
        target, replacement = cast(str, args["target"]), cast(str, args["replacement"])
        count = original.count(target)
        if not target or count == 0 or (count != 1 and not args.get("replace_all", False)):
            return ToolExecutionResult(call.call_id, call.name, False, "target_not_unique_or_missing")
        _atomic_write(path, original.replace(target, replacement))
        return self._result(call, ctx, b"ok")

    def _exec_bash(self, call: ToolCallRequest, ctx: ExecLoopContext,
                   args: dict[str, object]) -> ToolExecutionResult:
        """Host shell ONLY for a direct-full grant or coder with
        BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED=true; NEVER confined ro/restricted coder.
        """
        if ctx.profile != "direct-full" and not (ctx.profile == "coder" and ctx.unrestricted_coder):
            return _err(call, "bash requires unrestricted execution mode", ERR_EXEC_LOOP_TOOL_FORBIDDEN)
        if not ctx.canonical_cwd or not os.path.isabs(ctx.canonical_cwd):
            return _err(call, "invalid_cwd", "invalid_cwd")
        remaining = (self._deadline_s - time.monotonic() if self._deadline_s is not None
                     else ctx.limits.tool_timeout_s)
        if remaining <= 0:
            return _err(call, "session budget exhausted", ERR_EXEC_LOOP_CANCELLED)
        timeout = resolve_effective_tool_timeout(cast(float | None, args.get("timeout_s")),
                                                 ctx.limits, remaining)
        with self._lock:
            if self._closed:
                return _err(call, "cancelled", ERR_EXEC_LOOP_CANCELLED)
            if self._active_pgid is not None:
                raise ValueError("runtime_busy")
            proc = subprocess.Popen(["/bin/sh", "-c", cast(str, args["command"])],
                                    cwd=ctx.canonical_cwd, env=build_sanitized_child_env(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            self._active_pgid, self._active_proc = proc.pid, proc
        try:
            raw, lost, timed_out, cancelled = self._drain(proc, ctx, timeout)
        finally:
            self._terminate_pgid(proc.pid)
            self._release_process(proc)
        text, truncated = truncate_tool_output(raw, ctx.limits.tool_output_max_bytes)
        return ToolExecutionResult(call.call_id, call.name,
                                   proc.returncode == 0 and not timed_out and not cancelled,
                                   text, truncated or lost, proc.returncode,
                                   ERR_EXEC_LOOP_CANCELLED if cancelled else "tool_timeout" if timed_out else None)

    def _release_process(self, proc: subprocess.Popen[bytes]) -> None:
        """Дождаться ведущего процесса и освободить канал и активный слот."""
        _ = proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
        with self._lock:
            self._active_pgid = self._active_proc = None

    def _drain(self, proc: subprocess.Popen[bytes], ctx: ExecLoopContext,
               timeout: float) -> tuple[bytes, bool, bool, bool]:
        """Осушать канал до EOF, сохраняя ограниченные начало и хвост."""
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        if self._deadline_s is not None:
            deadline = min(deadline, self._deadline_s)
        cap = max(0, ctx.limits.tool_output_max_bytes) + 4096
        raw, total = b"", 0
        with selectors.DefaultSelector() as selector:
            _ = selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                cancelled, timed_out = self._cancelled(), time.monotonic() >= deadline
                if cancelled or timed_out:
                    break
                if not selector.select(min(POLL_SLICE_S, max(0.0, deadline - time.monotonic()))):
                    continue
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    if proc.poll() is not None:
                        break
                    time.sleep(POLL_SLICE_S)
                    continue
                total += len(chunk)
                raw += chunk
                if len(raw) > cap:
                    raw = raw[:cap // 2] + raw[-(cap - cap // 2):]
        lost = total > len(raw)
        if lost:
            middle = cap // 2
            raw = raw[:middle] + f"\n...[truncated {total - len(raw)} bytes]...\n".encode() + raw[middle:]
        return raw, lost, timed_out, cancelled or self._cancelled()

    def _terminate_pgid(self, pgid: int) -> None:
        """Завершить группу мягко, затем принудительно после периода ожидания."""
        with self._termination_lock:
            with self._lock:
                proc = self._active_proc
            try:
                os.killpg(pgid, signal.SIGTERM)
                deadline = time.monotonic() + TERMINATE_GRACE_S
                while time.monotonic() < deadline:
                    if proc is not None and proc.poll() is not None:
                        break
                    time.sleep(min(POLL_SLICE_S, max(0.0, deadline - time.monotonic())))
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self) -> None:
        """Закрыть исполнитель и остановить активную группу процессов."""
        with self._lock:
            self._closed = True
            pgid = self._active_pgid
        if pgid is not None:
            self._terminate_pgid(pgid)
