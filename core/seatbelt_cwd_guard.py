from __future__ import annotations

import json
import logging
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, cast

from core.agy_flag_config import select_agy_config_path
from core.agy_snapshot_limits import snapshot_read_limits, snapshot_size_error

__all__ = [
    "SANDBOX_EXEC_BIN", "SEATBELT_DENY_CWD_WRITE_FLAG", "build_deny_cwd_write_profile",
    "is_seatbelt_supported", "load_seatbelt_deny_cwd_write_enabled", "maybe_wrap_seatbelt_argv",
    "parse_strict_bool", "resolve_seatbelt_deny_cwd_write_enabled", "wrap_argv_with_seatbelt",
]

_LOG = logging.getLogger(__name__)
SEATBELT_DENY_CWD_WRITE_FLAG: Final[str] = "BRIDGE_AGY_SEATBELT_DENY_CWD_WRITE_ENABLED"
SANDBOX_EXEC_BIN: Final[str] = "/usr/bin/sandbox-exec"
_BOOL_TOKENS: Final[dict[str, bool]] = {
    "1": True, "true": True, "yes": True, "on": True,
    "0": False, "false": False, "no": False, "off": False,
}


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


def is_seatbelt_supported(*, platform: str | None = None, sandbox_bin: str = SANDBOX_EXEC_BIN) -> bool:
    """Return True iff macOS Seatbelt ``sandbox-exec`` is available and executable."""
    effective_platform = sys.platform if platform is None else platform
    return effective_platform == "darwin" and os.path.isfile(sandbox_bin) and os.access(sandbox_bin, os.X_OK)


def wrap_argv_with_seatbelt(
    argv: Sequence[str], cwd: str | Path, *, platform: str | None = None, sandbox_bin: str = SANDBOX_EXEC_BIN,
) -> tuple[str, ...]:
    """Fail-closed wrap ``argv`` in ``sandbox-exec -p <profile>`` (idempotent)."""
    if not argv:
        raise ValueError("empty_argv")
    if not is_seatbelt_supported(platform=platform, sandbox_bin=sandbox_bin):
        raise RuntimeError("seatbelt_unavailable")
    profile = build_deny_cwd_write_profile(cwd)
    if argv[0] == sandbox_bin:
        if len(argv) >= 4 and argv[1] == "-p" and argv[2] == profile and not argv[3].startswith("-"):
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
    return (wrap_argv_with_seatbelt(argv, cwd, platform=platform, sandbox_bin=sandbox_bin), True)


def parse_strict_bool(raw: object) -> bool | None:
    """Parse a strict boolean token; ``None`` means invalid or empty."""
    if isinstance(raw, bool):
        return raw
    return _BOOL_TOKENS.get(raw.strip().lower()) if isinstance(raw, str) else None


def resolve_seatbelt_deny_cwd_write_enabled(
    snapshot: Mapping[str, object] | None, env: Mapping[str, str],
) -> bool | None:
    """Resolve snapshot over env; absent -> False, ``None`` -> explicit INVALID."""
    if isinstance(snapshot, Mapping) and SEATBELT_DENY_CWD_WRITE_FLAG in snapshot:
        return parse_strict_bool(snapshot[SEATBELT_DENY_CWD_WRITE_FLAG])
    if SEATBELT_DENY_CWD_WRITE_FLAG in env and str(env[SEATBELT_DENY_CWD_WRITE_FLAG]).strip() != "":
        return parse_strict_bool(env[SEATBELT_DENY_CWD_WRITE_FLAG])
    return False


def _reject_constant(token: str) -> object:
    raise ValueError(f"non_finite_json_constant:{token}")


def _read_snapshot(path: str | Path, max_bytes: int) -> dict[str, object]:
    """Read a bounded regular-file JSON object without following links; raise on any defect."""
    nofollow, nonblock = getattr(os, "O_NOFOLLOW", None), getattr(os, "O_NONBLOCK", None)
    if not nofollow or not nonblock:
        raise ValueError("snapshot_open_flags_unavailable")
    with os.fdopen(os.open(path, os.O_RDONLY | nofollow | nonblock), "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or snapshot_size_error(str(path), max_bytes):
            raise ValueError("snapshot_not_regular_or_oversized")
        raw = fh.read(st.st_size + 1)
    if len(raw) != st.st_size:
        raise ValueError("snapshot_changed_during_read")
    data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    if not isinstance(data, dict):
        raise ValueError("snapshot_not_object")
    return cast("dict[str, object]", data)


def load_seatbelt_deny_cwd_write_enabled(
    default_path: str | Path | None = None, *, env: Mapping[str, str] | None = None,
) -> bool | None:
    """Load the flag from config/env; ``None`` means INVALID and the caller must refuse spawn."""
    environ: Mapping[str, str] = os.environ if env is None else env
    default = str(default_path) if default_path is not None else None
    try:
        selected, _ = select_agy_config_path(environ, default_path=default, allow_legacy_hub=False)
        if selected is None:
            return resolve_seatbelt_deny_cwd_write_enabled(None, environ)
        try:
            st = os.lstat(selected)
        except FileNotFoundError:
            return resolve_seatbelt_deny_cwd_write_enabled(None, environ)
        if not stat.S_ISREG(st.st_mode):
            return None
        _, max_bytes = snapshot_read_limits(environ)
        return resolve_seatbelt_deny_cwd_write_enabled(_read_snapshot(selected, max_bytes), environ)
    except Exception as exc:
        _LOG.warning("agy_seatbelt_config_invalid err=%s", type(exc).__name__)
        return None
