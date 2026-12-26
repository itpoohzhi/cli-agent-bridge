from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from core.agy_flag_config import select_agy_config_path
from core.agy_reasoning_flags import SQLITE_REASONING_JSON_KEY
from core.agy_snapshot_limits import snapshot_read_limits


def _read_regular_file(path: Path, max_bytes: int) -> bytes | None:
    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        raw = stream.read(st.st_size + 1)
        return raw if len(raw) == st.st_size else None


def _read_config() -> bytes | None:
    try:
        path, _ = select_agy_config_path(allow_legacy_hub=False)
        if not path:
            return None
        return _read_regular_file(Path(path).expanduser(), snapshot_read_limits()[1])
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None


def agy_resume_config_sha256() -> str:
    raw = _read_config()
    return sha256(raw).hexdigest() if raw is not None else ""


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate config key")
    return result


def _invalid_constant(token: str) -> None:
    raise ValueError(token)


def agy_resume_config_v2_sha256(raw: bytes | None = None) -> str:
    if raw is None and (raw := _read_config()) is None:
        return ""
    try:
        obj = json.loads(
            raw.decode(), object_pairs_hook=_unique, parse_constant=_invalid_constant
        )
        if isinstance(obj, dict):
            obj.pop(SQLITE_REASONING_JSON_KEY, None)
            canonical = json.dumps(
                obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            return "v2:" + sha256(canonical.encode()).hexdigest()
    except (ValueError, RecursionError):
        pass
    return sha256(raw).hexdigest()


def sync_resume_config_digests(
    prev_v1: str | None, prev_v2: str | None, fetch_v1: Callable[[], str]
) -> tuple[bool, str, str]:
    if fetch_v1 is agy_resume_config_sha256:
        raw = _read_config()
        cur_v1 = sha256(raw).hexdigest() if raw is not None else ""
        cur_v2 = agy_resume_config_v2_sha256(raw) if raw is not None else ""
    else:
        cur_v1, cur_v2 = fetch_v1(), ""
    changed = prev_v1 is not None and cur_v1 != prev_v1
    compatible = cur_v2.startswith("v2:") and cur_v2 == prev_v2
    return changed and not compatible, cur_v1, cur_v2
