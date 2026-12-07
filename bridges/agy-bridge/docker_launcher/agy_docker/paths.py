"""Path eligibility, deny roots and mount validation for the agy docker bridge."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .contracts import DockerConfig, MountSpec
from .ephemeral_cwd import classify_ephemeral_cwd

_SAFE_ID = re.compile(r"[A-Za-z0-9._-]+")
_IMG_NAME = re.compile(r"img-[A-Za-z0-9_-]+")
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f,"]')
_DENY_NAMES: tuple[str, ...] = (
    ".dsh", ".config", ".gemini", ".ssh", ".aws", ".gnupg", ".kube", ".docker",
    "Library/Keychains", ".netrc", ".git-credentials", ".npmrc",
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
    while True:
        if current.is_symlink():
            return False
        if current == base:
            return True
        current = current.parent


def _raw_symlink_free(raw_path: Path, raw_base: Path) -> bool:
    """Symlink check on the raw chain (abspath only, never resolve())."""
    base = Path(os.path.abspath(str(raw_base.expanduser())))
    return _symlink_free(Path(os.path.abspath(str(raw_path.expanduser()))), base)


def _owned_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _empty_owned_dir(path: Path) -> bool:
    try:
        return _owned_dir(path) and next(path.iterdir(), None) is None
    except OSError:
        return False


def parse_add_dirs(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Collect --add-dir values; reject empty/control/comma/quote values (injection)."""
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


def _deny_roots(cfg: DockerConfig) -> tuple[Path, ...]:
    guarded = mandatory_deny_roots(cfg.real_home, cfg.extra_deny_roots)
    state = (_resolved(cfg.runtime_state.root),) if cfg.runtime_state.enabled else ()
    return (*guarded, _resolved(cfg.slots_root), _resolved(cfg.launch_root), *state)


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


def _sandbox_ok(cfg: DockerConfig, workspace: Path) -> bool:
    raw = cfg.sandbox_dir.expanduser()
    if raw.is_symlink() or not _raw_symlink_free(raw, cfg.workspace.expanduser()):
        return False
    sandbox = _resolved(cfg.sandbox_dir)
    if not _contained(sandbox, workspace) or sandbox == workspace:
        return False
    if _overlaps(sandbox, workspace / "runtime"):
        return False
    if _overlaps(sandbox, _resolved(cfg.slots_root)):
        return False
    return not sandbox.exists() or _owned_dir(sandbox)


def _git_env(cfg: DockerConfig) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(cfg.real_home),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
    }


def _git_out(cfg: DockerConfig, cwd: Path, args: Sequence[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            check=False, timeout=cfg.cleanup_timeout_s, env=_git_env(cfg),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _git_root(cfg: DockerConfig, cwd: Path) -> Path | None:
    out = _git_out(cfg, cwd, ("rev-parse", "--show-toplevel"))
    return _resolved(Path(out.splitlines()[0])) if out else None


def _fs_git_root(resolved: Path) -> tuple[Path | None, str]:
    for cand in (resolved, *resolved.parents):
        try:
            info = (cand / ".git").lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return cand, "deny"
        return cand, "ok"
    return None, "none"


def _classify_git(cfg: DockerConfig, resolved: Path, workspace: Path) -> tuple[str, Path, Path, bool, str]:
    fs_root, state = _fs_git_root(resolved)
    if fs_root is None:
        return "ineligible", resolved, resolved, False, "not_git_repo"
    if state != "ok":
        return "deny", resolved, fs_root, False, "git_file_or_symlink_denied"
    git_root = _git_root(cfg, resolved)
    if git_root is None:
        return "ineligible", resolved, resolved, False, "not_git_repo"
    if git_root != fs_root:
        return "deny", resolved, fs_root, False, "git_root_mismatch"
    if _git_out(cfg, fs_root, ("config", "--local", "--get", "core.worktree")):
        return "deny", resolved, fs_root, False, "git_worktree_override"
    home = _resolved(cfg.real_home)
    guarded = (*_deny_roots(cfg), workspace)
    if fs_root in {Path(fs_root.anchor), home} or any(_overlaps(fs_root, g) for g in guarded):
        return "deny", resolved, fs_root, False, "denied_git_root"
    return "git", resolved, fs_root, True, "git_repo"


def _classify(cfg: DockerConfig, cwd: Path, resolved: Path, workspace: Path) -> tuple[str, Path, Path, bool, str]:
    zc = _zc_state(cwd, resolved, workspace)
    if zc is not None:
        detail = "zc_empty_cwd" if zc == "zc" else "zc_cwd_unsafe"
        return zc, resolved, resolved, False, detail
    sandbox = _resolved(cfg.sandbox_dir)
    if resolved in {workspace, sandbox}:
        if _sandbox_ok(cfg, workspace):
            return "sandbox", sandbox, sandbox, True, "bridge_sandbox"
        return "deny", sandbox, sandbox, False, "sandbox_unsafe"
    if _contained(resolved, workspace):
        return "deny", resolved, resolved, False, "workspace_path_unsafe"
    ephem = classify_ephemeral_cwd(cfg, cwd, resolved, workspace, _deny_roots(cfg))
    if ephem is not None:
        return ephem
    return _classify_git(cfg, resolved, workspace)


def classify_cwd(cfg: DockerConfig, cwd: Path) -> tuple[str, Path, Path, bool, str]:
    """Return (cls, effective_cwd, mount_root, writable, detail) for a requested cwd."""
    resolved = _resolved(cwd)
    workspace = _resolved(cfg.workspace)
    cls, eff, root, writable, detail = _classify(cfg, cwd, resolved, workspace)
    if _unsafe_text(str(eff)) or _unsafe_text(str(root)):
        return "deny", resolved, resolved, False, "unsafe_mount_path"
    return cls, eff, root, writable, detail


def _dir_target_ok(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    return _symlink_free(path, Path(path.anchor))


def _add_dir_scope(cfg: DockerConfig, resolved: Path, workspace: Path, primary: Path, primary_writable: bool) -> bool:
    if resolved.parent == workspace and _IMG_NAME.fullmatch(resolved.name) is not None:
        return _owned_dir(resolved)
    if not primary_writable or resolved == primary:
        return False
    if primary == workspace or primary == _resolved(cfg.sandbox_dir):
        return False
    return _contained(resolved, primary)


def _add_dir_deny_roots(cfg: DockerConfig, resolved: Path, workspace: Path) -> tuple[Path, ...]:
    base_deny = mandatory_deny_roots(cfg.real_home, cfg.extra_deny_roots)
    dsh_root = _resolved(cfg.real_home) / ".dsh"
    state = (_resolved(cfg.runtime_state.root),) if cfg.runtime_state.enabled else ()
    infra = (_resolved(cfg.slots_root), _resolved(cfg.launch_root), *state)
    is_img = _IMG_NAME.fullmatch(resolved.name) is not None and _owned_dir(resolved)
    if resolved.parent == workspace and is_img and _contained(workspace, dsh_root):
        ws_deny = (workspace / "runtime", *infra)
        extra = tuple(_resolved(x) for x in cfg.extra_deny_roots)
        return (*ws_deny, *extra, *(r for r in base_deny if r != dsh_root))
    return (*base_deny, *infra)


def _validate_single_add_dir(cfg: DockerConfig, raw: str, workspace: Path, primary: Path, primary_writable: bool) -> tuple[Path | None, str | None]:
    if _unsafe_text(raw):
        return None, "add_dir_invalid_value"
    candidate = Path(raw).expanduser()
    resolved = _resolved(candidate)
    if candidate.is_symlink() or not _dir_target_ok(resolved):
        return None, "add_dir_unsafe"
    guarded = _add_dir_deny_roots(cfg, resolved, workspace)
    if any(_overlaps(resolved, item) for item in guarded):
        return None, "add_dir_deny_root"
    if not _add_dir_scope(cfg, resolved, workspace, primary, primary_writable):
        return None, "add_dir_out_of_scope"
    return resolved, None


def validate_add_dirs(cfg: DockerConfig, raw_dirs: Sequence[str],
    primary_mount: Path, primary_writable: bool,
) -> tuple[tuple[MountSpec, ...], str | None]:
    """Validate extra RO mounts; fail closed ((), reason) on any unsafe entry."""
    workspace = _resolved(cfg.workspace)
    primary = _resolved(primary_mount)
    mounts: list[MountSpec] = []
    seen: set[Path] = set()
    for raw in raw_dirs:
        resolved, reason = _validate_single_add_dir(cfg, raw, workspace, primary, primary_writable)
        if resolved is None:
            return (), reason
        if resolved not in seen:
            seen.add(resolved)
            mounts.append(MountSpec(source=resolved, destination=resolved, writable=False))
    return tuple(mounts), None
