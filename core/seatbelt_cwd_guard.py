from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

__all__ = [
    "SANDBOX_EXEC_BIN",
    "SEATBELT_DENY_CWD_WRITE_FLAG",
    "build_deny_cwd_write_profile",
    "is_seatbelt_supported",
    "maybe_wrap_seatbelt_argv",
    "wrap_argv_with_seatbelt",
]

SEATBELT_DENY_CWD_WRITE_FLAG: Final[str] = "BRIDGE_AGY_SEATBELT_DENY_CWD_WRITE_ENABLED"
SANDBOX_EXEC_BIN: Final[str] = "/usr/bin/sandbox-exec"


def _has_forbidden_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in {'"', "\\"} for ch in value)


def build_deny_cwd_write_profile(cwd: str | Path) -> str:
    """Build a macOS Seatbelt profile that denies writes under resolved ``cwd``."""
    if not isinstance(cwd, (str, Path)):
        raise ValueError("invalid_seatbelt_cwd")
    raw = os.fspath(cwd)
    if not raw or not raw.strip() or not os.path.isabs(raw):
        raise ValueError("invalid_seatbelt_cwd")
    if _has_forbidden_chars(raw):
        raise ValueError("invalid_seatbelt_cwd")
    resolved = os.path.realpath(raw)
    if (
        not resolved
        or not os.path.isabs(resolved)
        or resolved == "/"
        or _has_forbidden_chars(resolved)
    ):
        raise ValueError("invalid_seatbelt_cwd")
    return f'(version 1)\n(allow default)\n(deny file-write* (subpath "{resolved}"))\n'


def is_seatbelt_supported(
    *,
    platform: str | None = None,
    sandbox_bin: str = SANDBOX_EXEC_BIN,
) -> bool:
    """Return True iff macOS Seatbelt ``sandbox-exec`` is available and executable."""
    effective_platform = sys.platform if platform is None else platform
    return (
        effective_platform == "darwin"
        and os.path.isfile(sandbox_bin)
        and os.access(sandbox_bin, os.X_OK)
    )


def wrap_argv_with_seatbelt(
    argv: Sequence[str],
    cwd: str | Path,
    *,
    platform: str | None = None,
    sandbox_bin: str = SANDBOX_EXEC_BIN,
) -> tuple[str, ...]:
    """Fail-closed wrap ``argv`` in ``sandbox-exec -p <profile>`` (idempotent)."""
    if not argv:
        raise ValueError("empty_argv")
    if not is_seatbelt_supported(platform=platform, sandbox_bin=sandbox_bin):
        raise RuntimeError("seatbelt_unavailable")
    profile = build_deny_cwd_write_profile(cwd)
    if argv[0] == sandbox_bin:
        if (
            len(argv) >= 4
            and argv[1] == "-p"
            and argv[2] == profile
            and not argv[3].startswith("-")
        ):
            return tuple(argv)
        raise ValueError("conflicting_seatbelt_argv")
    if argv[0].startswith("-"):
        raise ValueError("invalid_argv_command")
    return (sandbox_bin, "-p", profile, *argv)


def maybe_wrap_seatbelt_argv(
    argv: Sequence[str],
    *,
    cwd: str | Path | None,
    enabled: bool,
    emulate_tools: bool,
    has_attachments: bool = False,
    zero_canon: bool = False,
    platform: str | None = None,
    sandbox_bin: str = SANDBOX_EXEC_BIN,
) -> tuple[tuple[str, ...], bool]:
    """Opt-in wrapper for emulate-tools turns without attachments or zero-canon."""
    if not (enabled and emulate_tools and not has_attachments and not zero_canon):
        return (tuple(argv), False)
    if cwd is None or not str(cwd).strip():
        raise ValueError("seatbelt_cwd_required")
    wrapped = wrap_argv_with_seatbelt(
        argv,
        cwd,
        platform=platform,
        sandbox_bin=sandbox_bin,
    )
    return (wrapped, True)
