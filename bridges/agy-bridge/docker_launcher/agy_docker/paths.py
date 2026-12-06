"""Path eligibility, deny roots and mount validation for the agy docker bridge."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .contracts import DockerConfig, MountSpec

_SAFE_ID = re.compile(r"[A-Za-z0-9._-]+")
_IMG_NAME = re.compile(r"img-[A-Za-z0-9_-]+")
_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f,]")
_DENY_NAMES: tuple[str, ...] = (
    ".dsh",
    ".config",
    ".gemini",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
)


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(str(path)))


def _contained(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _overlaps(left: Path, right: Path) -> bool:
    return _contained(left, right) or _contained(right, left)


def _unsafe_text(value: str) -> bool:
    return not value.strip() or _BAD_CHARS.search(value) is not None


def _symlink_free(path: Path, base: Path) -> bool:
    if not _contained(path, base):
        return False
    current = path
    while not current.is_symlink():
        if current == base:
            return True
        current = current.parent
    return False


def _owned_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _empty_owned_dir(path: Path) -> bool:
    if not _owned_dir(path):
        return False
    try:
        return next(path.iterdir(), None) is None
    except OSError:
        return False


def parse_add_dirs(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Collect --add-dir values; reject empty/control/comma values (mount injection)."""
    dirs: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg == "--add-dir":
            index += 1
            if index >= len(argv) or argv[index] == "--":
                return [], "add_dir_missing_value"
            value = argv[index]
        elif arg.startswith("--add-dir="):
            value = arg[len("--add-dir=") :]
        else:
            index += 1
            continue
        if _unsafe_text(value):
            return [], "add_dir_invalid_value"
        dirs.append(value)
        index += 1
    return dirs, None


def mandatory_deny_roots(home: Path, extra: Sequence[Path] = ()) -> tuple[Path, ...]:
    """Credential/config roots that must never be exposed to a container."""
    base = _resolved(home)
    roots: list[Path] = [base / name for name in _DENY_NAMES]
    for item in extra:
        candidate = _resolved(item)
        if candidate not in roots:
            roots.append(candidate)
    return tuple(roots)


def _is_zc_path(resolved: Path, workspace: Path) -> bool:
    runtime = workspace / "runtime"
    if resolved == runtime / "agy-zc-static-cwd":
        return True
    if resolved.parent != runtime / "agy-zc-cwd":
        return False
    name = resolved.name
    return name.startswith("turn-") and _SAFE_ID.fullmatch(name[5:]) is not None


def _zc_state(cwd: Path, resolved: Path, workspace: Path) -> str | None:
    if not _is_zc_path(resolved, workspace):
        return None
    if cwd.is_symlink() or not _symlink_free(resolved, workspace):
        return "deny"
    return "zc" if _empty_owned_dir(resolved) else "deny"


def _sandbox_ok(sandbox: Path, workspace: Path) -> bool:
    if not _contained(sandbox, workspace) or not _symlink_free(sandbox, workspace):
        return False
    return not sandbox.exists() or _owned_dir(sandbox)


def _git_root(cfg: DockerConfig, cwd: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=cfg.cleanup_timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return None
    return _resolved(Path(out.splitlines()[0]))


def _git_root_denied(cfg: DockerConfig, root: Path, workspace: Path) -> bool:
    home = _resolved(cfg.real_home)
    if root == Path(root.anchor) or root == home:
        return True
    guarded = mandatory_deny_roots(home, cfg.extra_deny_roots)
    guarded += (workspace, _resolved(cfg.slots_root))
    return any(_overlaps(root, item) for item in guarded)


def _classify_git(
    cfg: DockerConfig, resolved: Path, workspace: Path
) -> tuple[str, Path, Path, bool, str]:
    root = _git_root(cfg, resolved)
    if root is None:
        return "ineligible", resolved, resolved, False, "not_git_repo"
    if _git_root_denied(cfg, root, workspace):
        return "deny", resolved, root, False, "denied_git_root"
    if not _contained(resolved, root):
        return "ineligible", resolved, resolved, False, "not_git_repo"
    return "git", resolved, root, True, "git_repo"


def classify_cwd(cfg: DockerConfig, cwd: Path) -> tuple[str, Path, Path, bool, str]:
    """Return (cls, effective_cwd, mount_root, writable, detail) for a requested cwd."""
    resolved = _resolved(cwd)
    workspace = _resolved(cfg.workspace)
    zc = _zc_state(cwd, resolved, workspace)
    if zc is not None:
        detail = "zc_empty_cwd" if zc == "zc" else "zc_cwd_unsafe"
        return zc, resolved, resolved, False, detail
    sandbox = _resolved(cfg.sandbox_dir)
    if resolved == workspace or resolved == sandbox:
        if _sandbox_ok(sandbox, workspace):
            return "sandbox", sandbox, sandbox, True, "bridge_sandbox"
        return "deny", sandbox, sandbox, False, "sandbox_unsafe"
    return _classify_git(cfg, resolved, workspace)


def _dir_target_ok(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    return _symlink_free(path, Path(path.anchor))


def _add_dir_scope(
    cfg: DockerConfig,
    resolved: Path,
    workspace: Path,
    primary: Path,
    primary_writable: bool,
) -> bool:
    if resolved.parent == workspace and _IMG_NAME.fullmatch(resolved.name) is not None:
        return _owned_dir(resolved)
    if not primary_writable or resolved == primary:
        return False
    if primary == workspace or primary == _resolved(cfg.sandbox_dir):
        return False
    return _contained(resolved, primary)


def validate_add_dirs(
    cfg: DockerConfig,
    raw_dirs: Sequence[str],
    primary_mount: Path,
    primary_writable: bool,
) -> tuple[tuple[MountSpec, ...], str | None]:
    """Validate extra RO mounts; fail closed ((), reason) on any unsafe entry."""
    workspace = _resolved(cfg.workspace)
    primary = _resolved(primary_mount)
    mounts: list[MountSpec] = []
    seen: set[Path] = set()
    for raw in raw_dirs:
        if _unsafe_text(raw):
            return (), "add_dir_invalid_value"
        candidate = Path(raw).expanduser()
        resolved = _resolved(candidate)
        if candidate.is_symlink() or not _dir_target_ok(resolved):
            return (), "add_dir_unsafe"
        if not _add_dir_scope(cfg, resolved, workspace, primary, primary_writable):
            return (), "add_dir_out_of_scope"
        if resolved not in seen:
            seen.add(resolved)
            mounts.append(MountSpec(source=resolved, destination=resolved, writable=False))
    return tuple(mounts), None
