"""Bounded nonblocking stderr capture, secret redaction, and child failure diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
import re
import select
from typing import Callable, Mapping, Sequence

_LOGGER = logging.getLogger("core.stdio_resident.child_diagnostics")
_REDACT_PLACEHOLDER = "[REDACTED]"
_READ_CHUNK_BYTES = 4096
_DEFAULT_SETTLE_S = 0.2
_DEFAULT_MAX_STDERR_BYTES = 4096
_DEFAULT_MAX_STDERR_LINES = 64
_FORBIDDEN_PAYLOAD_KEYS = ("raw_tail", "raw_stderr", "prompt", "stdin_payload")

_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s'\"&;,]+")
_URL_CRED_RE = re.compile(r"(://|^|\s)([^:/@\s]+):([^@\s]+)@")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:access_)?(?:token|api_?key|key|secret|password|passwd|auth)=)([^&#\s]+)"
)
_ENV_SECRET_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|PROMPT))\s*([=:])\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class ChildDiagnosticsConfig:
    """Validated configuration for bounded child diagnostics and settle window."""

    settle_s: float = _DEFAULT_SETTLE_S
    max_stderr_bytes: int = _DEFAULT_MAX_STDERR_BYTES
    max_stderr_lines: int = _DEFAULT_MAX_STDERR_LINES


def _parse_nonneg_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{field_name} must be a non-negative finite number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} is not a valid float") from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(f"{field_name} must be finite and >= 0")
    return parsed


def _parse_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str)):
        raise ValueError(f"{field_name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} is not a valid integer") from exc
    if parsed <= 0:
        raise ValueError(f"{field_name} must be > 0")
    return parsed


def _pick_config_value(
    key: str,
    env_key: str,
    env: Mapping[str, str],
    overrides: Mapping[str, object],
    default: object,
) -> object:
    if key in overrides:
        return overrides[key]
    if env_key in env:
        raw = env[env_key]
        if isinstance(raw, str) and raw.strip() == "":
            return default
        return raw
    return default


def parse_child_diagnostics_config(
    env: Mapping[str, str],
    overrides: Mapping[str, object] | None = None,
) -> ChildDiagnosticsConfig:
    """Parse diagnostics config with precedence overrides > env > defaults (fail-closed)."""
    ov = overrides if overrides is not None else {}
    settle_raw = _pick_config_value(
        "settle_s", "CHILD_DIAGNOSTICS_SETTLE_S", env, ov, _DEFAULT_SETTLE_S
    )
    bytes_raw = _pick_config_value(
        "max_stderr_bytes", "CHILD_DIAGNOSTICS_MAX_STDERR_BYTES", env, ov, _DEFAULT_MAX_STDERR_BYTES
    )
    lines_raw = _pick_config_value(
        "max_stderr_lines", "CHILD_DIAGNOSTICS_MAX_STDERR_LINES", env, ov, _DEFAULT_MAX_STDERR_LINES
    )
    return ChildDiagnosticsConfig(
        settle_s=_parse_nonneg_float(settle_raw, "settle_s"),
        max_stderr_bytes=_parse_positive_int(bytes_raw, "max_stderr_bytes"),
        max_stderr_lines=_parse_positive_int(lines_raw, "max_stderr_lines"),
    )


def redact_diagnostic_text(text: str, prompt_fragments: Sequence[str] = ()) -> str:
    """Redact secrets, credentials, URL tokens, and prompt fragments from diagnostic text."""
    cleaned = text
    unique_fragments = sorted({frag for frag in prompt_fragments if frag}, key=len, reverse=True)
    for fragment in unique_fragments:
        cleaned = cleaned.replace(fragment, _REDACT_PLACEHOLDER)
    cleaned = _BEARER_RE.sub(rf"\1 {_REDACT_PLACEHOLDER}", cleaned)
    cleaned = _URL_CRED_RE.sub(rf"\1\2:{_REDACT_PLACEHOLDER}@", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(rf"\1{_REDACT_PLACEHOLDER}", cleaned)
    cleaned = _ENV_SECRET_RE.sub(rf"\1\2{_REDACT_PLACEHOLDER}", cleaned)
    return _SK_TOKEN_RE.sub(_REDACT_PLACEHOLDER, cleaned)


class BoundedStderrCollector:
    """Collects child stderr non-blockingly and exposes bounded redacted snapshots."""

    def __init__(self, max_bytes: int, *, max_lines: int = _DEFAULT_MAX_STDERR_LINES) -> None:
        self._max_bytes = _parse_positive_int(max_bytes, "max_stderr_bytes")
        self._max_lines = _parse_positive_int(max_lines, "max_stderr_lines")
        self._raw_cap = max(self._max_bytes * 4, 8192)
        self._buf = bytearray()
        self._total_bytes_seen = 0
        self._truncated = False

    @property
    def truncated(self) -> bool:
        """Whether collected stderr exceeded byte or line limits."""
        return self._truncated

    def feed(self, data: bytes | bytearray | memoryview) -> int:
        """Append raw stderr bytes while keeping the internal buffer bounded."""
        chunk = bytes(data)
        if not chunk:
            return 0
        self._total_bytes_seen += len(chunk)
        self._buf.extend(chunk)
        if len(self._buf) > self._raw_cap:
            del self._buf[: len(self._buf) - self._raw_cap]
            self._truncated = True
        if self._total_bytes_seen > self._max_bytes or self._buf.count(b"\n") > self._max_lines:
            self._truncated = True
        return len(chunk)

    def drain_nonblocking(self, fd: int) -> int:
        """Read all currently available bytes from fd without blocking on an open pipe."""
        if isinstance(fd, bool) or fd < 0:
            return 0
        prev_blocking = self._set_nonblocking(fd)
        total = 0
        try:
            while True:
                try:
                    readable, _, _ = select.select([fd], [], [], 0.0)
                except (OSError, ValueError):
                    break
                if not readable:
                    break
                chunk = self._read_available_chunk(fd)
                if not chunk:
                    break
                total += self.feed(chunk)
        finally:
            self._restore_blocking(fd, prev_blocking)
        return total

    def _set_nonblocking(self, fd: int) -> bool | None:
        try:
            prev = os.get_blocking(fd)
            if prev:
                os.set_blocking(fd, False)
            return prev
        except OSError:
            return None

    def _restore_blocking(self, fd: int, prev_blocking: bool | None) -> None:
        if prev_blocking:
            try:
                os.set_blocking(fd, True)
            except OSError:
                pass

    def _read_available_chunk(self, fd: int) -> bytes:
        while True:
            try:
                return os.read(fd, _READ_CHUNK_BYTES)
            except InterruptedError:
                continue
            except (BlockingIOError, OSError):
                return b""

    def snapshot_redacted(self, prompt_fragments: Sequence[str] = ()) -> str:
        """Return redacted stderr bounded to max_lines and max_bytes in UTF-8."""
        raw_text = bytes(self._buf).decode("utf-8", errors="replace")
        redacted = redact_diagnostic_text(raw_text, prompt_fragments)
        lines = redacted.splitlines(keepends=True)
        if len(lines) > self._max_lines:
            lines = lines[-self._max_lines :]
            self._truncated = True
        bounded = "".join(lines)
        encoded = bounded.encode("utf-8")
        if len(encoded) > self._max_bytes:
            bounded = encoded[-self._max_bytes :].decode("utf-8", errors="ignore")
            self._truncated = True
        return bounded


class ChildTurnDiagnostics:
    """Tracks per-turn child I/O lifecycle and emits redacted failure payloads."""

    def __init__(
        self,
        config: ChildDiagnosticsConfig,
        *,
        prompt_fragments: Sequence[str] = (),
        emit_fn: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self.config = config
        self.accepted_input = False
        self.output_seen = False
        self.stdin_write_error: str | None = None
        self.stderr_collector = BoundedStderrCollector(
            config.max_stderr_bytes, max_lines=config.max_stderr_lines
        )
        self._prompt_fragments = tuple(frag for frag in prompt_fragments if frag)
        self._emit_fn = emit_fn

    def mark_input_accepted(self) -> None:
        """Record that child accepted stdin turn input."""
        self.accepted_input = True

    def mark_output_seen(self) -> None:
        """Record that child produced at least one stdout event/byte."""
        self.output_seen = True

    def mark_stdin_write_error(self, exc: BaseException) -> None:
        """Record the exception class name of a stdin write failure."""
        self.stdin_write_error = type(exc).__name__

    def _classify_event(self, *, exit_code: int | None, reason: str) -> str:
        if exit_code is not None and not self.accepted_input:
            return "child_exited_before_input"
        if self.stdin_write_error is not None and exit_code is None:
            return "stdin_write_error"
        if self.accepted_input and not self.output_seen:
            return "child_exited_before_output"
        if self.output_seen:
            if reason and reason != "child_exited_before_input":
                return reason
            return "child_exited_after_output"
        return reason or "child_diagnostic_failure"

    def emit_failure(self, *, exit_code: int | None, reason: str = "") -> dict[str, object]:
        """Build, log, and emit a sanitized diagnostic payload without raw secrets or prompts."""
        safe_reason = redact_diagnostic_text(reason, self._prompt_fragments) if reason else ""
        event = self._classify_event(exit_code=exit_code, reason=safe_reason)
        stderr_tail = self.stderr_collector.snapshot_redacted(prompt_fragments=self._prompt_fragments)
        payload: dict[str, object] = {
            "event": event,
            "exit_code": exit_code,
            "reason": safe_reason,
            "accepted_input": self.accepted_input,
            "output_seen": self.output_seen,
            "stdin_write_error": self.stdin_write_error,
            "stderr_tail": stderr_tail,
            "stderr_truncated": self.stderr_collector.truncated,
            "settle_s": self.config.settle_s,
        }
        for forbidden_key in _FORBIDDEN_PAYLOAD_KEYS:
            payload.pop(forbidden_key, None)
        _LOGGER.warning(
            "child_diagnostic event=%s exit_code=%s accepted_input=%s output_seen=%s stdin_write_error=%s stderr_tail=%r",
            event,
            exit_code,
            self.accepted_input,
            self.output_seen,
            self.stdin_write_error,
            stderr_tail,
        )
        if self._emit_fn is not None:
            self._emit_fn(payload)
        return payload
