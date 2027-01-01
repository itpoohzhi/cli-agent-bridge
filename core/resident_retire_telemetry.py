"""Единый источник причин retire резидентного пула и безопасной классификации ошибок."""

from __future__ import annotations

from dataclasses import dataclass

ALLOWED_RETIRE_REASONS: frozenset[str] = frozenset(
    {
        # Причины жизненного цикла слота.
        "unsafe_conv_dir",
        "warm_arm_failed",
        "cold_arm_failed",
        "cid_conflict",
        "stale_generation_or_idx",
        "late_commit_guard",
        "postdrain_max_idx_failed",
        "turn_not_clean",
        "exception",
        "release_retire",
        # Причины из should_keep_slot_on_parse_error.
        "disabled",
        "not_parse_error",
        "dead_transport",
        "not_owner",
        "lane_poisoned",
        "dirty_boundary",
        # Типизированные причины execute.
        "timeout",
        "broken_pipe",
        "os_error",
        "resident_stream_error",
        "live_parser_error",
        "client_disconnected",
        "telemetry_error",
    }
)
ALLOWED_RETIRE_ACTIONS: frozenset[str] = frozenset(
    {
        "RETRY_PRE_EMISSION",
        "TERMINAL_ERROR_AFTER_REASONING",
        "TERMINAL_ERROR_POST_EMISSION_NO_RETRY",
        "OK",
    }
)
ALLOWED_TIMEOUT_PHASES: frozenset[str] = frozenset(
    {"idle", "first_progress", "safety_cap", "unknown"}
)
ALLOWED_STREAM_ERROR_CODES: frozenset[str] = frozenset(
    {
        "client_disconnected",
        "first_progress_timeout",
        "worker_idle_timeout",
        "native_tool_early_stop",
        "frame_overflow",
        "transport_eof",
        "protocol_error",
        "final_error",
        "unknown",
    }
)


@dataclass(frozen=True, slots=True)
class RetireDiag:
    """Диагностика retire без секретов и пользовательских данных."""

    reason: str
    action: str | None = None
    exc_class: str | None = None
    errno: int | None = None
    timeout_phase: str | None = None
    stream_code: str | None = None

    def to_suffix(self) -> str:
        """Форматирует заполненные дополнительные поля для строки лога."""
        fields: tuple[tuple[str, str | int | None], ...] = (
            ("action", self.action),
            ("exc_class", self.exc_class),
            ("errno", self.errno),
            ("timeout_phase", self.timeout_phase),
            ("stream_code", self.stream_code),
        )
        return " ".join(f"{key}={value}" for key, value in fields if value is not None)


def normalize_retire_reason(raw: str) -> tuple[str, str | None]:
    """Разбирает `reason[:action]`, заменяя неизвестные значения на `invalid`."""
    base, sep, suffix = raw.partition(":")
    norm_base = base if base in ALLOWED_RETIRE_REASONS else "invalid"
    norm_action: str | None = None
    if sep:
        norm_action = suffix if suffix in ALLOWED_RETIRE_ACTIONS else "invalid"
    return norm_base, norm_action


ALLOWED_EXC_CLASSES: frozenset[str] = frozenset(
    {
        "TimeoutError",
        "BrokenPipeError",
        "OSError",
        "ResidentStreamError",
        "LiveParserError",
        "RuntimeError",
        "ValueError",
        "TypeError",
        "KeyError",
        "AttributeError",
        "ConnectionError",
        "ConnectionResetError",
        "EOFError",
        "InterruptedError",
        "PermissionError",
        "FileNotFoundError",
        "MemoryError",
        "RecursionError",
        "CancelledError",
        "UnicodeDecodeError",
        "JSONDecodeError",
        "LookupError",
        "IndexError",
        "ArithmeticError",
    }
)


def _safe_attr(exc: BaseException, name: str) -> object:
    """Безопасное чтение атрибута исключения без риска подменить исходный сбой."""
    try:
        return getattr(exc, name, None)
    except Exception:
        return None


def classify_execute_exception(exc: BaseException) -> RetireDiag:
    """Классифицирует исключение execute по закрытым allowlist без чтения текста."""
    raw_cls = type(exc).__name__
    exc_class = str(raw_cls) if type(raw_cls) is str and raw_cls in ALLOWED_EXC_CLASSES else "other"

    raw_errno = _safe_attr(exc, "errno")
    err_no = raw_errno if (type(raw_errno) is int and 0 < raw_errno < 200) else None
    raw_phase = _safe_attr(exc, "timeout_phase")
    timeout_phase = (
        str(raw_phase)
        if type(raw_phase) is str and raw_phase in ALLOWED_TIMEOUT_PHASES
        else None
    )
    raw_code = _safe_attr(exc, "code")
    stream_code = (
        str(raw_code)
        if type(raw_code) is str and raw_code in ALLOWED_STREAM_ERROR_CODES
        else None
    )
    raw_kind = _safe_attr(exc, "error_kind")
    if (
        stream_code is None
        and type(raw_kind) is str
        and raw_kind in ALLOWED_STREAM_ERROR_CODES
    ):
        stream_code = str(raw_kind)

    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if "ResidentStreamError" in mro_names:
        if stream_code == "client_disconnected":
            reason = "client_disconnected"
        elif timeout_phase is not None or stream_code in {
            "first_progress_timeout",
            "worker_idle_timeout",
        }:
            reason = "timeout"
            timeout_phase = timeout_phase or (
                "first_progress" if stream_code == "first_progress_timeout" else "idle"
            )
        else:
            reason = "resident_stream_error"
    elif "LiveParserError" in mro_names:
        reason = "live_parser_error"
    elif isinstance(exc, TimeoutError):
        reason = "timeout"
        timeout_phase = timeout_phase or "unknown"
    elif isinstance(exc, BrokenPipeError):
        reason = "broken_pipe"
    elif isinstance(exc, OSError):
        reason = "os_error"
    else:
        reason = "exception"

    return RetireDiag(
        reason=reason,
        exc_class=exc_class,
        errno=err_no,
        timeout_phase=timeout_phase,
        stream_code=stream_code,
    )
