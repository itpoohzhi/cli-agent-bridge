"""Приватные HOME-песочницы Zero-Canon и флаги GigaRC.

Это OS/filesystem boundary adapter — ЕДИНСТВЕННЫЙ модуль пакета `core.session_plane`, которому
разрешён I/O (os, pathlib, atomic-запись 0600, чтение флагов). Четыре policy-модуля пакета
(`identity.py`, `capabilities.py`, `lifecycle_policy.py`, `directive_codec.py`) — строго Zero-I/O
и не должны импортировать os/pathlib/shutil/subprocess/socket/urllib/io/tempfile/fcntl
(контролируется AST-тестом в `tests/test_session_plane_security.py`).
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from core.zero_canon_fs import read_gigarc_bool, read_regular_file_nofollow, resolve_hub_dynamic_config, write_atomic_0600

DEFAULT_ZC_SLOTS_ROOT = Path.home() / ".dsh/run/zc-slots"
_DEFAULT_KEY_PATH = Path.home() / ".dsh/run/internal_directive.key"
_SAFE_SLOT = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_FORBIDDEN_ROOTS = {Path("/tmp"), Path("/private/tmp")}
_FLAG_NAMES = (
    "BRIDGE_SESSION_PLANE_ENABLED", "BRIDGE_ZERO_CANON_KEYED_RESIDENT_ENABLED",
    "BRIDGE_AGY_DRAIN_EARLY_EXIT_ENABLED", "BRIDGE_AGY_SIGNED_DIRECTIVE_ENABLED",
    "BRIDGE_PASSTHROUGH_CANONICAL_AFFINITY_ENABLED",
    "BRIDGE_SESSION_PLANE_PROMPT_CACHE_KEY_ENABLED",
)


def _checked_root(root: Path) -> Path:
    root = Path(root).expanduser()
    if root.is_symlink():
        raise ValueError("base_root must not be a symlink")
    resolved = root.resolve(strict=False)
    if resolved in _FORBIDDEN_ROOTS or any(p in _FORBIDDEN_ROOTS for p in resolved.parents):
        raise ValueError("base_root must not be under /tmp")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or stat.S_IMODE(root.stat().st_mode) != 0o700:
        os.chmod(root, 0o700)
    return resolved


def load_or_create_directive_key(path: Path | None = None) -> bytes:
    """Читает или атомарно создаёт приватный 32-байтный ключ."""
    target = Path(path) if path is not None else _DEFAULT_KEY_PATH
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("directive key path must not contain a symlink")
    parent_st = target.parent.stat()
    if parent_st.st_uid != os.getuid() or (stat.S_IMODE(parent_st.st_mode) & 0o022) != 0:
        raise ValueError("directive key parent directory has unsafe owner or permissions")
    try:
        data = read_regular_file_nofollow(target)
    except FileNotFoundError:
        data = secrets.token_bytes(32)
        try:
            write_atomic_0600(target, data)
        except FileExistsError:
            data = read_regular_file_nofollow(target)
    if len(data) != 32:
        raise ValueError("directive key must be 32 bytes")
    mode = stat.S_IMODE(target.stat().st_mode)
    if mode != 0o600:
        raise ValueError("directive key must have mode 0600")
    return data


_OWNER_META_NAME = ".owner.json"


def record_zc_slot_owner(
    slot_dir: Path,
    *,
    hub_pid: int | None = None,
    slot_pgid: int | None = None,
    base_root: Path | None = None,
) -> None:
    """Атомарно фиксирует владельца (hub_pid/slot_pgid) в `<slot>/.owner.json` (0600)."""
    root = _checked_root(base_root or DEFAULT_ZC_SLOTS_ROOT)
    target_dir = Path(slot_dir)
    if target_dir.is_symlink() or not target_dir.is_dir() or not _inside(target_dir, root):
        raise ValueError("refusing owner metadata outside base_root")
    meta: dict[str, int] = {}
    if hub_pid is not None and int(hub_pid) > 0:
        meta["hub_pid"] = int(hub_pid)
    if slot_pgid is not None and int(slot_pgid) > 0:
        meta["slot_pgid"] = int(slot_pgid)
    if not meta:
        return
    meta_path = target_dir / _OWNER_META_NAME
    if meta_path.is_symlink():
        raise ValueError("owner metadata must not be a symlink")
    payload = json.dumps(meta, sort_keys=True).encode("utf-8")
    tmp_path = target_dir / f".tmp_{_OWNER_META_NAME}_{secrets.token_hex(8)}"
    fd = os.open(os.fspath(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(os.fspath(tmp_path), os.fspath(meta_path))
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def allocate_zc_slot_home(slot_id: str, *, base_root: Path | None = None) -> Path:
    """Выделяет `<base>/<slot>/home` с правами 0700 и метаданными владельца."""
    if not isinstance(slot_id, str) or _SAFE_SLOT.fullmatch(slot_id) is None:
        raise ValueError("unsafe slot_id")
    root = _checked_root(base_root or DEFAULT_ZC_SLOTS_ROOT)
    slot_dir = root / slot_id
    if slot_dir.exists() and slot_dir.is_symlink():
        raise ValueError("slot directory must not be a symlink")
    slot_dir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(slot_dir, 0o700)
    home = slot_dir / "home"
    if home.exists() and home.is_symlink():
        raise ValueError("slot home must not be a symlink")
    home.mkdir(mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
    record_zc_slot_owner(slot_dir, hub_pid=os.getpid(), base_root=root)
    return home


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
        return True
    except (FileNotFoundError, ValueError):
        return False


_CODEX_ARG0_LINK_NAMES = frozenset({"applypatch", "apply_patch"})


def _is_allowed_codex_arg0_symlink(item: Path, home: Path) -> bool:
    """Fail-closed allowlist внутренних busybox-симлинков Codex (`.codex/tmp/arg0-*/codex-arg0*/`)."""
    try:
        if item.name not in _CODEX_ARG0_LINK_NAMES:
            return False
        rel = item.relative_to(home).parts
        if len(rel) != 5 or rel[0] != ".codex" or rel[1] != "tmp":
            return False
        if not rel[2].startswith("arg0-") or not rel[3].startswith("codex-arg0") or rel[4] != item.name:
            return False
        parents = (home / rel[0], home / rel[0] / rel[1], home / rel[0] / rel[1] / rel[2], home / rel[0] / rel[1] / rel[2] / rel[3])
        if any(p.is_symlink() or not p.is_dir() for p in parents):
            return False
        return item.is_file() and not item.is_dir()
    except (OSError, ValueError):
        return False


def _is_allowed_muse_keychains_symlink(item: Path, home: Path) -> bool:
    """Fail-closed allowlist macOS Keychains-симлинка Muse (`home/Library/Keychains -> ~/Library/Keychains`)."""
    if sys.platform != "darwin":
        return False
    try:
        if item.relative_to(home).parts != ("home", "Library", "Keychains"):
            return False
        lib_dir = home / "home" / "Library"
        if (home / "home").is_symlink() or lib_dir.is_symlink() or not lib_dir.is_dir():
            return False
        expected = (Path.home() / "Library" / "Keychains").resolve(strict=True)
        return item.resolve(strict=True) == expected
    except (OSError, ValueError):
        return False


def _is_allowed_qoder_logs_symlink(item: Path, home: Path) -> bool:
    """Fail-closed allowlist ротационного лога Qoder (`.qoder/logs/latest -> runs/<ts>`)."""
    try:
        if item.relative_to(home).parts != (".qoder", "logs", "latest"):
            return False
        qoder_dir = home / ".qoder"
        logs_dir = qoder_dir / "logs"
        runs_dir = logs_dir / "runs"
        if qoder_dir.is_symlink() or not qoder_dir.is_dir():
            return False
        if logs_dir.is_symlink() or not logs_dir.is_dir():
            return False
        if runs_dir.is_symlink() or not runs_dir.is_dir():
            return False
        expected_runs = runs_dir.resolve(strict=True)
        resolved = item.resolve(strict=True)
        return resolved.is_dir() and resolved.parent == expected_runs
    except (OSError, ValueError):
        return False


def verify_zc_slot_home(home_dir: Path, *, base_root: Path | None = None) -> tuple[bool, str]:
    """Проверяет владельца, права, containment и отсутствие утечек в HOME."""
    try:
        root = _checked_root(base_root or DEFAULT_ZC_SLOTS_ROOT)
        home = Path(home_dir)
        if home.is_symlink() or not home.is_dir() or not _inside(home, root):
            return False, "invalid_home_path"
        st = home.stat()
        if stat.S_IMODE(st.st_mode) != 0o700:
            return False, "invalid_mode"
        if st.st_uid != os.getuid():
            return False, "invalid_owner"
        for current, dirs, files in os.walk(home, topdown=False, followlinks=False):
            for name in (*dirs, *files):
                item = Path(current) / name
                if item.is_symlink() and not (
                    _is_allowed_codex_arg0_symlink(item, home)
                    or _is_allowed_muse_keychains_symlink(item, home)
                    or _is_allowed_qoder_logs_symlink(item, home)
                ):
                    return False, "symlink_detected"
                if item.name.lower() == "history.jsonl" or (item.name.lower().startswith("mcp") and item.name.lower().endswith(".json")):
                    return False, "forbidden_file"
        return True, "ok"
    except (OSError, ValueError):
        return False, "verification_error"


def cleanup_zc_slot_home(home_dir: Path, *, base_root: Path | None = None) -> None:
    """Удаляет HOME только после строгой проверки containment."""
    root = _checked_root(base_root or DEFAULT_ZC_SLOTS_ROOT)
    home = Path(home_dir)
    if not home.exists():
        return
    if home.is_symlink() or not _inside(home, root):
        raise ValueError("refusing cleanup outside base_root")
    for current, dirs, files in os.walk(home, topdown=False, followlinks=False):
        for name in (*files, *dirs):
            item = Path(current) / name
            if item.is_symlink() or item.is_file():
                item.unlink(missing_ok=True)
            elif item.is_dir():
                item.rmdir()
    home.rmdir()


DEFAULT_ZC_ORPHAN_STALE_AGE_S = 600.0
ENV_ZC_ORPHAN_STALE_AGE_S = "BRIDGE_ZC_ORPHAN_STALE_AGE_S"


def _resolve_zc_orphan_stale_age_s(
    stale_age_s: float | None = None, environ: Mapping[str, str] | None = None
) -> float:
    """Порог возраста (с) для уборки сирот; <= 0 или нефинитное значение (NaN/inf) выключает уборку (fail-safe)."""
    if stale_age_s is not None:
        val = float(stale_age_s)
        return 0.0 if not math.isfinite(val) else val
    source = os.environ if environ is None else environ
    raw = str(source.get(ENV_ZC_ORPHAN_STALE_AGE_S, "")).strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            return DEFAULT_ZC_ORPHAN_STALE_AGE_S
        return 0.0 if not math.isfinite(parsed) else parsed
    return DEFAULT_ZC_ORPHAN_STALE_AGE_S


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _has_live_owner(entry: Path) -> bool:
    """Возвращает True, если в `<slot>/.owner.json` указан живой hub_pid или slot_pgid (fail-safe при ошибке чтения/схемы)."""
    meta_path = entry / _OWNER_META_NAME
    if not meta_path.exists() and not meta_path.is_symlink():
        return False
    try:
        raw = read_regular_file_nofollow(meta_path)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return True
    except (OSError, ValueError):
        return True
    has_id = False
    for key in ("hub_pid", "slot_pgid"):
        if key not in data:
            continue
        val = data[key]
        if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
            return True
        has_id = True
    if not has_id:
        return True
    hub_pid = data.get("hub_pid")
    slot_pgid = data.get("slot_pgid")
    if isinstance(hub_pid, int) and _is_pid_alive(hub_pid):
        return True
    if isinstance(slot_pgid, int) and _is_pgid_alive(slot_pgid):
        return True
    return False


def _entry_latest_mtime(entry: Path) -> float:
    """Самый свежий mtime по всему поддереву слота без перехода по симлинкам."""
    latest = entry.stat(follow_symlinks=False).st_mtime
    for current, dirs, files in os.walk(entry, topdown=True, followlinks=False):
        cur_path = Path(current)
        try:
            latest = max(latest, cur_path.stat(follow_symlinks=False).st_mtime)
        except OSError:
            pass
        for name in (*dirs, *files):
            item = cur_path / name
            try:
                latest = max(latest, item.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
    return latest


def sweep_orphan_zc_slots(
    base_root: Path | None = None,
    stale_age_s: float | None = None,
    *,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Стартовая уборка устаревших осиротевших `zc-*` каталогов в `zc-slots` (best-effort, fail-safe)."""
    min_age = _resolve_zc_orphan_stale_age_s(stale_age_s, environ)
    if not math.isfinite(min_age) or min_age <= 0.0:
        return 0
    root_raw = Path(base_root or DEFAULT_ZC_SLOTS_ROOT).expanduser()
    if not root_raw.exists() or root_raw.is_symlink() or not root_raw.is_dir():
        return 0
    try:
        root = _checked_root(root_raw)
    except (OSError, ValueError):
        return 0
    now_ts = time.time() if now is None else float(now)
    swept = 0
    for entry in sorted(root.iterdir()):
        if not entry.name.startswith("zc-") or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if _has_live_owner(entry):
                continue
            if (now_ts - _entry_latest_mtime(entry)) < min_age:
                continue
            cleanup_zc_slot_home(entry, base_root=root)
            swept += 1
        except (OSError, ValueError):
            continue
    return swept


def _flag(name: str, environ: Mapping[str, str] | None, config_path: Path | None) -> bool:
    cfg = config_path if config_path is not None else resolve_hub_dynamic_config(environ)
    return read_gigarc_bool(name, cfg, environ=environ, default=False)


def is_session_plane_enabled(environ: Mapping[str, str] | None = None, *, config_path: Path | None = None) -> bool:
    return _flag(_FLAG_NAMES[0], environ, config_path)


def is_zero_canon_keyed_resident_enabled(environ: Mapping[str, str] | None = None, *, config_path: Path | None = None) -> bool:
    return _flag(_FLAG_NAMES[1], environ, config_path)


def is_agy_drain_early_exit_enabled(environ: Mapping[str, str] | None = None, *, config_path: Path | None = None) -> bool:
    return _flag(_FLAG_NAMES[2], environ, config_path)


def is_agy_signed_directive_enabled(environ: Mapping[str, str] | None = None, *, config_path: Path | None = None) -> bool:
    return _flag(_FLAG_NAMES[3], environ, config_path)


def is_passthrough_canonical_affinity_enabled(environ: Mapping[str, str] | None = None, *, config_path: Path | None = None) -> bool:
    return _flag(_FLAG_NAMES[4], environ, config_path)


def is_session_plane_prompt_cache_key_enabled(
    environ: Mapping[str, str] | None = None, *, config_path: Path | None = None
) -> bool:
    return _flag(_FLAG_NAMES[5], environ, config_path)
