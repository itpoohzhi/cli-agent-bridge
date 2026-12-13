"""Pure classification and bounded diagnostics for CLI upstream failures."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DiagConfig:
    max_tail_bytes: int = 4096
    diag_v2_enabled: bool = False


@dataclass(frozen=True)
class UpstreamOutcome:
    rc: int | None
    reason: str
    stdout_text: str
    stderr_text: str


@dataclass(frozen=True)
class UpstreamDiagResult:
    http_status: int
    category: str
    diag_tail: str
    truncated: bool


def diag_config_from_env(environ: Mapping[str, str]) -> DiagConfig:
    try:
        limit = int(environ.get("CLAUDE_DIAG_MAX_TAIL_BYTES", "4096"))
    except (TypeError, ValueError, OverflowError):
        limit = 4096
    enabled = str(environ.get("CLAUDE_DIAG_V2", "0")).strip().lower()
    return DiagConfig(max(0, min(limit, 4096)), enabled in {"1", "true", "yes", "on"})


def is_watchdog_stop_reason(stop: bool, reason: str) -> bool:
    return bool(stop and reason in ("first_token_timeout", "idle_timeout", "absolute_cap"))


def watchdog_http_status(reason: str) -> int:
    if reason in ("first_token_timeout", "idle_timeout", "absolute_cap", "timeout"):
        return 504
    return 502


def extract_stdout_error_text(out: Mapping[str, Any]) -> str:
    result = out.get("result")
    result = result if isinstance(result, Mapping) else {}
    is_error = bool(result.get("is_error") or out.get("is_error"))
    for value in (result.get("result"), out.get("error")):
        if isinstance(value, str) and value:
            if is_error or "api error" in value.lower():
                return value
    return ""


def _classification(rc: int | None, reason: str, text: str) -> tuple[int, str]:
    combined = f"{reason}\n{text}".lower()
    timeout_markers = (
        "first_token_timeout", "idle_timeout", "absolute_cap", "timeout",
        "timed out", "tls", "ssl", "certificate", "proxy no response",
        "proxy_no_response", "proxy did not respond",
    )
    if any(marker in combined for marker in timeout_markers):
        return 504, "PROXY_NO_RESPONSE"
    if "econnreset" in combined or "connection reset" in combined:
        return 502, "ECONNRESET"
    if re.search(r"\b429\b|rate[ _-]?limit", combined):
        return 429, "RATE_LIMIT"
    if rc not in (None, 0) or reason or text:
        return 502, "UPSTREAM_ERROR"
    return 200, "OK"


def _bounded_tail(text: str, limit: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    limit = max(0, min(limit, 4096))
    if len(encoded) <= limit:
        return text, False
    if limit == 0:
        return "", True
    return encoded[-limit:].decode("utf-8", errors="ignore"), True


def classify_cli_upstream(
    outcome: UpstreamOutcome,
    redactor: Callable[[str], str],
    config: DiagConfig,
) -> UpstreamDiagResult:
    combined = "\n".join(
        part for part in (outcome.stderr_text, outcome.stdout_text) if part
    )
    sanitized = redactor(combined)
    status, category = _classification(outcome.rc, outcome.reason, sanitized)
    tail, truncated = _bounded_tail(sanitized, config.max_tail_bytes)
    return UpstreamDiagResult(status, category, tail, truncated)
