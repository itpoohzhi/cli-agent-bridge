"""Fail-closed Zero-Canon clean-home isolation for in-process ``agy`` turns."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from core.agy_zero_canon import (
    AGY_CANON_FILE_NAMES,
    AGY_ZC_AUTH_RELPATHS,
    filter_agy_settings,
    serialize_agy_json,
    zero_canon_settings_cli_arg,
)
from core.cli_turn_flags import build_turn_cli_flags
from core.subbridge_zero_canon import is_zero_canon_profile
from core.stdio_resident.turn_error_sse import ResidentTurnError, TurnErrorResponse
from core.zero_canon_fs import (
    cleanup_ephemeral_zc_cwd,
    ensure_private_dir,
    make_ephemeral_zc_cwd,
    read_regular_file_nofollow,
    remove_entry,
    replace_atomic_0600,
    replace_atomic_text_0600,
    sanitize_zero_canon_env,
)

__all__ = [
    "AgyIsolationError",
    "AgyTurnIsolation",
    "apply_agy_zero_canon_argv",
    "is_zero_canon_turn",
    "prepare_agy_turn_isolation",
]

_ERR_TYPE = "upstream_error"
_CANON_SCAN_DIRS = (
    ".",
    ".gemini",
    ".gemini/antigravity-cli",
    ".gemini/config",
)


class AgyIsolationError(ResidentTurnError):
    """Fail-closed agy isolation failure mapped onto a resident turn error."""

    def __init__(self, code: str, message: str, *, http_status: int = 502) -> None:
        err_code = (
            "zero_canon_unsupported_by_driver"
            if http_status == 503
            else "zero_canon_attestation_failed"
        )
        full = f"{code}: {message}"
        body: dict[str, object] = {
            "error": {"message": full, "type": _ERR_TYPE, "code": err_code}
        }
        sse = f"data: {json.dumps(body, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        response = TurnErrorResponse(
            status=http_status,
            error_type=_ERR_TYPE,
            code=err_code,
            message=full,
            sse=sse,
            body=body,
            headers={},
        )
        super().__init__(response)
        self.code = code
        self.http_status = http_status


@dataclass(frozen=True, slots=True)
class AgyTurnIsolation:
    """Per-turn isolation artefacts handed to the agy runtime."""

    env: dict[str, str]
    cwd: str | None
    extra_cli_flags: tuple[str, ...]
    zero_canon_clean_home: bool
    is_zero_canon: bool
    ephemeral_home: Path | None = None
    ephemeral_cwd: Path | None = None


def is_zero_canon_turn(ctx: object) -> bool:
    """Return True when either strict turn profile source is Zero-Canon."""
    handler = getattr(ctx, "handler", None)
    identity = getattr(ctx, "resident_identity", None)
    candidates = (
        getattr(handler, "_review_profile", None),
        getattr(identity, "review_profile", None),
    )
    return any(isinstance(p, str) and is_zero_canon_profile(p) for p in candidates)


def apply_agy_zero_canon_argv(
    argv: Sequence[str], extra_flags: Sequence[str]
) -> list[str]:
    """Strip prior ``--settings`` flags and append the isolating flags last."""
    base = list(argv)
    if not extra_flags:
        return base
    cleaned: list[str] = []
    skip_next = False
    for token in base:
        if skip_next:
            skip_next = False
            continue
        if token == "--settings":
            skip_next = True
            continue
        if token.startswith("--settings="):
            continue
        cleaned.append(token)
    cleaned.extend(extra_flags)
    return cleaned


def _resolve_source_home(child_env: Mapping[str, str]) -> Path:
    raw = child_env.get("AGY_REAL_HOME") or child_env.get("HOME") or str(Path.home())
    home = Path(raw).expanduser()
    if home.is_symlink() or not home.is_dir():
        raise AgyIsolationError(
            "zero_canon_home_failed",
            f"source HOME is missing or a symlink: {home}",
        )
    return home


def _copy_auth_files(source_home: Path, zc_home: Path) -> None:
    copied = 0
    for rel in AGY_ZC_AUTH_RELPATHS:
        src = source_home / rel
        if src.is_symlink():
            raise AgyIsolationError(
                "zero_canon_symlink_refused", f"auth path is a symlink: {rel}"
            )
        if not src.exists():
            continue
        try:
            data = read_regular_file_nofollow(src)
        except OSError as exc:
            raise AgyIsolationError(
                "zero_canon_auth_missing", f"cannot read auth file {rel}: {exc}"
            ) from exc
        dst = zc_home / rel
        ensure_private_dir(dst.parent)
        replace_atomic_0600(dst, data)
        copied += 1
    if copied == 0:
        raise AgyIsolationError(
            "zero_canon_auth_missing", "no agy auth files found in source HOME"
        )


def _copy_filtered_settings(source_home: Path, zc_home: Path) -> None:
    src = source_home / ".gemini" / "antigravity-cli" / "settings.json"
    if src.is_symlink():
        raise AgyIsolationError(
            "zero_canon_symlink_refused", "settings.json is a symlink"
        )
    if not src.exists():
        return
    try:
        raw = read_regular_file_nofollow(src)
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise AgyIsolationError(
            "zero_canon_home_failed", f"cannot read settings.json: {exc}"
        ) from exc
    filtered = filter_agy_settings(parsed if isinstance(parsed, dict) else {})
    dst = zc_home / ".gemini" / "antigravity-cli" / "settings.json"
    ensure_private_dir(dst.parent)
    replace_atomic_text_0600(dst, serialize_agy_json(filtered))


def _assert_no_canon_files(zc_home: Path, zc_cwd: Path) -> None:
    for base in (zc_home, zc_cwd):
        for rel in _CANON_SCAN_DIRS:
            directory = (base / rel).resolve(strict=False)
            for name in AGY_CANON_FILE_NAMES:
                candidate = directory / name
                if candidate.exists() or candidate.is_symlink():
                    raise AgyIsolationError(
                        "zero_canon_canon_file_present",
                        f"canon file leaked into clean home: {candidate}",
                    )


def _seed_empty_layout(zc_home: Path) -> None:
    ensure_private_dir(zc_home / ".config", mode=0o700)
    cli_dir = zc_home / ".gemini" / "antigravity-cli"
    for rel in ("builtin/skills", "builtin/plugins"):
        ensure_private_dir(cli_dir / rel, mode=0o500)
    for rel in ("conversations", "brain"):
        ensure_private_dir(cli_dir / rel, mode=0o700)


def _build_root(namespace_dir: Path | None) -> Path:
    if namespace_dir is not None:
        ensure_private_dir(namespace_dir)
        return Path(tempfile.mkdtemp(prefix="agy-zc-turn-", dir=str(namespace_dir)))
    return Path(tempfile.mkdtemp(prefix="agy-zc-turn-"))


def _isolation_flags() -> tuple[str, ...]:
    flags = build_turn_cli_flags("ask", zero_canon=True)
    return (*flags, "--settings", zero_canon_settings_cli_arg())


def _passthrough_isolation(ctx: object, child_env: Mapping[str, str]) -> AgyTurnIsolation:
    """Describe a non Zero-Canon turn: caller env and cwd, no isolation."""
    return AgyTurnIsolation(
        env=dict(child_env), cwd=getattr(ctx, "cwd", None) or None, extra_cli_flags=(),
        zero_canon_clean_home=False, is_zero_canon=False,
    )


def _setup_isolated_dir(source_home: Path, zc_root: Path) -> tuple[Path, Path]:
    """Populate the clean home and ephemeral cwd under zc_root."""
    zc_home = zc_root / "home"
    ensure_private_dir(zc_home)
    zc_cwd = make_ephemeral_zc_cwd(zc_root, prefix="cwd-")
    try:
        _copy_auth_files(source_home, zc_home)
        _copy_filtered_settings(source_home, zc_home)
        _seed_empty_layout(zc_home)
        _assert_no_canon_files(zc_home, zc_cwd)
    except BaseException:
        cleanup_ephemeral_zc_cwd(zc_cwd)
        raise
    return zc_home, zc_cwd


def _prepare_clean_home(
    source_home: Path, namespace_dir: Path | None
) -> tuple[Path, Path, Path]:
    zc_root: Path | None = None
    try:
        try:
            zc_root = _build_root(namespace_dir)
            zc_home, zc_cwd = _setup_isolated_dir(source_home, zc_root)
        except OSError as exc:
            raise AgyIsolationError(
                "zero_canon_home_failed", type(exc).__name__
            ) from exc
        return zc_root, zc_home, zc_cwd
    except BaseException:
        if zc_root is not None:
            remove_entry(zc_root)
        raise


@contextmanager
def prepare_agy_turn_isolation(
    ctx: object,
    child_env: Mapping[str, str],
    zero_canon_enabled: bool,
    *,
    namespace_dir: Path | None = None,
    source_env: Mapping[str, str] | None = None,
) -> Iterator[AgyTurnIsolation]:
    """Yield a fail-closed clean-home isolation for a single agy turn."""
    if not is_zero_canon_turn(ctx):
        yield _passthrough_isolation(ctx, child_env)
        return
    if not zero_canon_enabled:
        raise AgyIsolationError(
            "zero_canon_disabled", "Zero-Canon isolation is disabled for agy", http_status=503,
        )
    source_home = _resolve_source_home(source_env if source_env is not None else child_env)
    zc_root, zc_home, zc_cwd = _prepare_clean_home(source_home, namespace_dir)
    try:
        env = sanitize_zero_canon_env(child_env, zc_home)
        env.pop("AGY_REAL_HOME", None)
        yield AgyTurnIsolation(
            env=env,
            cwd=str(zc_cwd),
            extra_cli_flags=_isolation_flags(),
            zero_canon_clean_home=True,
            is_zero_canon=True,
            ephemeral_home=zc_home,
            ephemeral_cwd=zc_cwd,
        )
    finally:
        cleanup_ephemeral_zc_cwd(zc_cwd)
        remove_entry(zc_root)
