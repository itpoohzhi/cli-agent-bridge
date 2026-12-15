"""Persisted Zero-Canon slot HOME verification and env assembly (Codex & Muse)."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

from core.runtime_env import env_bool
from core.session_plane.zc_env_guard import verify_zc_slot_home
from core.sterile_runtime_tree import verify_qoder_runtime_plugins_tree
from core.zc_static_cwd_and_source import is_muse_driver, is_qoder_driver
from core.zero_canon_fs import ensure_private_dir, read_regular_file_nofollow, sanitize_zero_canon_env

MUSE_READY_MARKER = ".zc-muse-ready"
MUSE_ENV_KEYS: tuple[str, ...] = (
    "PATH", "LANG", "LC_ALL", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "MUSE_PROVIDER", "MUSE_PROXY_PORT",
)
_MUSE_FORBIDDEN_NAMES: tuple[str, ...] = (
    "AGENTS.md", "CLAUDE.md", "hooks", "hooks.json", "plugins", "skills",
)
_QODER_PLUGINS_NAME = "plugins"


def _verify_regular_0600_if_present(path: Path, *, required: bool) -> bool:
    if path.is_symlink():
        raise RuntimeError("zero_canon_dirty_home")
    if not path.exists():
        if required:
            raise RuntimeError("zero_canon_dirty_home")
        return False
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise RuntimeError("zero_canon_dirty_home") from exc
    if not stat.S_ISREG(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise RuntimeError("zero_canon_dirty_home")
    read_regular_file_nofollow(path)
    return True


def _verify_muse_slot_sterility(root: Path, zc_home: Path, zc_cfg: Path) -> None:
    if not verify_zc_slot_home(root)[0]:
        raise RuntimeError("zero_canon_dirty_home")
    if zc_home.is_symlink() or not zc_home.is_dir():
        raise RuntimeError("zero_canon_dirty_home")
    if (stat.S_IMODE(zc_home.stat().st_mode) & 0o077) != 0:
        raise RuntimeError("zero_canon_dirty_home")
    xdg_parents = (
        zc_home / ".config", zc_home / ".local", zc_home / ".cache",
        zc_home / ".local" / "share", zc_home / ".local" / "state", zc_home / "tmp", root / "tmp",
    )
    resolved_home = zc_home.resolve()
    for p in xdg_parents:
        if p.is_symlink():
            raise RuntimeError("zero_canon_dirty_home")
        if p.exists() and p != root / "tmp" and not p.resolve().is_relative_to(resolved_home):
            raise RuntimeError("zero_canon_dirty_home")
    for base in (root, zc_home, zc_cfg, zc_home / ".muse"):
        if base.is_symlink():
            raise RuntimeError("zero_canon_dirty_home")
        if base.is_dir():
            for name in _MUSE_FORBIDDEN_NAMES:
                if (base / name).exists() or (base / name).is_symlink():
                    raise RuntimeError("zero_canon_dirty_home")
    _verify_regular_0600_if_present(zc_cfg / "settings.json", required=True)
    _verify_regular_0600_if_present(zc_cfg / "auth.json", required=False)
    marker = zc_home / MUSE_READY_MARKER
    if marker.exists() or marker.is_symlink():
        _verify_regular_0600_if_present(marker, required=True)


def _persisted_codex_env(base_env: Mapping[str, str], root: Path) -> dict[str, str] | None:
    if not (root / ".codex" / "config.toml").exists():
        return None
    if not verify_zc_slot_home(root)[0]:
        raise RuntimeError("zero_canon_dirty_home")
    cleaned = sanitize_zero_canon_env(base_env, root)
    cleaned["CODEX_HOME"] = str(root / ".codex")
    cleaned["BRIDGE_ZERO_CANON"] = "1"
    return cleaned


def _validated_muse_bin(driver: object, base_env: Mapping[str, str]) -> str:
    verified = str(getattr(driver, "_verified_binary_path", "") or "").strip()
    if verified:
        return verified
    candidate = str(base_env.get("MUSE_BIN_PATH", "") or "").strip()
    if not candidate or any(ord(ch) < 32 for ch in candidate):
        return ""
    path = Path(candidate)
    return candidate if path.is_file() and not path.is_symlink() else ""


def _persisted_muse_env(driver: object, base_env: Mapping[str, str], root: Path) -> dict[str, str] | None:
    zc_home = root / "home"
    zc_cfg = zc_home / ".config" / "muse"
    settings = zc_cfg / "settings.json"
    auth = zc_cfg / "auth.json"
    marker = zc_home / MUSE_READY_MARKER
    if not (settings.exists() or settings.is_symlink() or marker.exists() or marker.is_symlink()):
        if auth.exists() or auth.is_symlink():
            raise RuntimeError("zero_canon_dirty_home")
        return None
    _verify_muse_slot_sterility(root, zc_home, zc_cfg)
    sanitized = sanitize_zero_canon_env(base_env, zc_home)
    env: dict[str, str] = {key: sanitized[key] for key in MUSE_ENV_KEYS if isinstance(sanitized.get(key), str)}
    bin_path = _validated_muse_bin(driver, base_env)
    if bin_path:
        env["MUSE_BIN_PATH"] = bin_path
        env["MUSE_BIN"] = bin_path
    resolved_root = root.resolve()
    resolved_home = zc_home.resolve()
    real_home = str(base_env.get("HOME") or Path.home())
    tmp_dir = zc_home / "tmp"
    ensure_private_dir(tmp_dir, 0o700)
    resolved_tmp = tmp_dir.resolve()
    if not resolved_home.is_relative_to(resolved_root) or not resolved_tmp.is_relative_to(resolved_home):
        raise RuntimeError("zero_canon_dirty_home")
    for xdg_dir in (zc_home / ".local", zc_home / ".local" / "share", zc_home / ".cache", zc_home / ".local" / "state"):
        ensure_private_dir(xdg_dir, 0o700)
    env["HOME"] = real_home
    env["XDG_CONFIG_HOME"] = str((zc_home / ".config").resolve())
    env["XDG_DATA_HOME"] = str((zc_home / ".local" / "share").resolve())
    env["XDG_CACHE_HOME"] = str((zc_home / ".cache").resolve())
    env["XDG_STATE_HOME"] = str((zc_home / ".local" / "state").resolve())
    env["TMPDIR"] = str(resolved_tmp)
    env["MUSE_NO_AUTO_UPDATE"] = "1"
    env["BRIDGE_ZERO_CANON"] = "1"
    return env


def _verify_qoder_slot_sterility(root: Path, qoder_dir: Path) -> None:
    """Fail closed unless the persisted slot and its `.qoder` dir are private and canon-free."""
    if not verify_zc_slot_home(root)[0]:
        raise RuntimeError("zero_canon_dirty_home")
    if (
        qoder_dir.is_symlink()
        or not qoder_dir.is_dir()
        or stat.S_IMODE(qoder_dir.stat().st_mode) & 0o077
        or not qoder_dir.resolve().is_relative_to(root.resolve())
    ):
        raise RuntimeError("zero_canon_dirty_home")
    for name in _MUSE_FORBIDDEN_NAMES:
        candidate = root / name
        if candidate.is_symlink() or candidate.exists():
            raise RuntimeError("zero_canon_dirty_home")
    sterile_runtime_tree = env_bool(
        os.environ, ("BRIDGE_QODER_STERILE_RUNTIME_TREE_ENABLED",), False
    )
    for name in _MUSE_FORBIDDEN_NAMES:
        candidate = qoder_dir / name
        if name == _QODER_PLUGINS_NAME and sterile_runtime_tree:
            if not verify_qoder_runtime_plugins_tree(qoder_dir)[0]:
                raise RuntimeError("zero_canon_dirty_home")
            continue
        if candidate.is_symlink() or candidate.exists():
            raise RuntimeError("zero_canon_dirty_home")


def _persisted_qoder_env(
    driver: object, base_env: Mapping[str, str], root: Path,
) -> dict[str, str] | None:
    """Return sterile persisted Qoder env, or None on the first turn (no `.qoder` yet)."""
    qoder_dir = root / ".qoder"
    if qoder_dir.is_symlink():
        raise RuntimeError("zero_canon_dirty_home")
    if not qoder_dir.exists():
        return None
    _verify_qoder_slot_sterility(root, qoder_dir)
    builder = getattr(driver, "build_zero_canon_env", None)
    if callable(builder):
        return dict(
            cast(Callable[[Mapping[str, str], str], Mapping[str, str]], builder)(
                base_env, str(root)
            )
        )
    root_str = str(root)
    env: dict[str, str] = sanitize_zero_canon_env(base_env, root)
    env["HOME"] = root_str
    env["QODER_CONFIG_DIR"] = str(qoder_dir)
    env["QODER_CLI_HOME"] = root_str
    env["XDG_CONFIG_HOME"] = os.path.join(root_str, ".config")
    env["XDG_DATA_HOME"] = os.path.join(root_str, ".local", "share")
    env["XDG_CACHE_HOME"] = os.path.join(root_str, ".cache")
    env["XDG_STATE_HOME"] = os.path.join(root_str, ".local", "state")
    env["BRIDGE_ZERO_CANON"] = "1"
    if "QODER_PERSONAL_ACCESS_TOKEN" in base_env:
        env["QODER_PERSONAL_ACCESS_TOKEN"] = base_env["QODER_PERSONAL_ACCESS_TOKEN"]
    return env


def build_persisted_zc_env(
    driver: object, base_env: Mapping[str, str], root: str | Path,
) -> dict[str, str] | None:
    """Return sterile persisted Zero-Canon env for Codex or Muse, else None on first turn."""
    root_path = Path(str(root))
    if is_muse_driver(driver):
        return _persisted_muse_env(driver, base_env, root_path)
    if is_qoder_driver(driver):
        return _persisted_qoder_env(driver, base_env, root_path)
    return _persisted_codex_env(base_env, root_path)
