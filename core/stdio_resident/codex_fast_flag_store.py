"""L1 I/O store for the restart-free Codex `fast` live flag."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Final, cast

from core.state_paths import resolve_state_dir
from core.stdio_resident.codex_service_tier import (
    FAST_FLAG_PATH_ENV,
    FAST_KILLSWITCH_PATH_ENV,
    CodexFastStatus,
    LiveFastFlagState,
    is_fast_all_enabled,
    is_service_tier_enabled,
)

_LIVE_FLAG_ENV_KEYS: Final[tuple[str, ...]] = (FAST_FLAG_PATH_ENV, "BRIDGE_STATE_DIR", FAST_KILLSWITCH_PATH_ENV)
_FLAG_CACHE_LOCK = threading.Lock()
_FLAG_CACHE: dict[Path, tuple[tuple[int, int], LiveFastFlagState]] = {}


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _should_read_live_flag(env: Mapping[str, str] | None) -> bool:
    return env is None or any(key in env for key in _LIVE_FLAG_ENV_KEYS)


def resolve_fast_flag_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve live fast-flag JSON path from `BRIDGE_CODEX_FAST_FLAG_PATH` or `resolve_state_dir(env)`."""
    raw = str(_env_source(env).get(FAST_FLAG_PATH_ENV) or "").strip()
    return Path(os.path.expanduser(raw)) if raw else resolve_state_dir(env) / "codex-fast-flag.json"


def is_fast_killswitch_file_active(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the external kill-switch file path is configured and exists."""
    if not _should_read_live_flag(env):
        return False
    raw = str(_env_source(env).get(FAST_KILLSWITCH_PATH_ENV) or "").strip()
    try:
        return bool(raw) and Path(os.path.expanduser(raw)).exists()
    except OSError:
        return False


def _read_cached_flag_file(flag_path: Path) -> LiveFastFlagState:
    try:
        st = flag_path.stat()
    except OSError:
        with _FLAG_CACHE_LOCK:
            _ = _FLAG_CACHE.pop(flag_path, None)
        return LiveFastFlagState()
    sig = (st.st_mtime_ns, st.st_size)
    with _FLAG_CACHE_LOCK:
        cached = _FLAG_CACHE.get(flag_path)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        raw_obj = cast("object", json.loads(flag_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return LiveFastFlagState()
    if not isinstance(raw_obj, dict):
        return LiveFastFlagState()
    raw = cast("dict[object, object]", raw_obj)
    state = LiveFastFlagState(fast_all=bool(raw.get("fast_all") is True), killswitch=bool(raw.get("killswitch") is True))
    with _FLAG_CACHE_LOCK:
        _FLAG_CACHE[flag_path] = (sig, state)
    return state


def read_live_fast_flag(env: Mapping[str, str] | None = None) -> LiveFastFlagState:
    """Read live fast-flag JSON with thread-safe `(st_mtime_ns, st_size)` caching."""
    if is_fast_killswitch_file_active(env):
        return LiveFastFlagState(fast_all=False, killswitch=True)
    if not _should_read_live_flag(env):
        return LiveFastFlagState()
    return _read_cached_flag_file(resolve_fast_flag_path(env))


def read_codex_fast_status(env: Mapping[str, str] | None = None) -> CodexFastStatus:
    """Return live fast-flag status snapshot evaluated against L0 policy."""
    state = read_live_fast_flag(env)
    return CodexFastStatus(
        fast_all=is_fast_all_enabled(env, flag_state=state),
        killswitch=state.killswitch,
        service_tier_enabled=is_service_tier_enabled(env, flag_state=state),
        flag_path=str(resolve_fast_flag_path(env)),
    )


def write_live_fast_flag(path: Path, state: LiveFastFlagState) -> LiveFastFlagState:
    """Atomically persist `LiveFastFlagState` via temp file + fsync + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    payload = {"fast_all": state.fast_all, "killswitch": state.killswitch}
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            _ = handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    with _FLAG_CACHE_LOCK:
        _ = _FLAG_CACHE.pop(path, None)
    return state
