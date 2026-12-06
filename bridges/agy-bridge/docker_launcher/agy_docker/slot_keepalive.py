from __future__ import annotations

import fcntl
import json
import math
import os
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, cast

TOKEN_NAME = "jetski-standalone-oauth-token"
OAUTH_ENDPOINT = "https://oauth2.googleapis.com/token"


class KeepaliveStatus(str, Enum):
    FRESH = "fresh"
    REFRESHED = "refreshed"
    SYNCED = "synced"
    ERROR = "error"


@dataclass(frozen=True)
class KeepaliveResult:
    status: KeepaliveStatus
    slot: str
    expiry_epoch: float | None = None
    reason: str = ""
    token_path: Path | None = None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
    except (OSError, ValueError, UnicodeError):
        pass
    return None


def read_active_slot_id(auth_root: Path) -> str | None:
    state = _read_json(auth_root / "state.json")
    active_id = state.get("active_id") if state is not None else None
    if isinstance(active_id, str) and active_id.strip():
        return active_id
    return None


def _expiry(token: Mapping[str, Any]) -> float | None:
    for key in ("expiry", "expiry_date"):
        value = token.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            if key == "expiry" and isinstance(value, str):
                try:
                    result = float(value)
                except ValueError:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    result = parsed.timestamp()
            elif isinstance(value, (str, int, float)):
                result = float(value)
            else:
                continue
            if key == "expiry_date" and result > 1e12:
                result /= 1000.0
            if math.isfinite(result):
                return result
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    return None


def _valid_token(path: Path) -> dict[str, Any] | None:
    token = _read_json(path)
    if token is None:
        return None
    access = token.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    return token if _expiry(token) is not None else None


def _atomic_write(path: Path, token: Mapping[str, Any]) -> None:
    payload = (json.dumps(dict(token), allow_nan=False) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        os.chmod(temporary_path, 0o600)
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    finally:
        if fd >= 0:
            os.close(fd)
        temporary_path.unlink(missing_ok=True)


@contextmanager
def _slot_lock(gemini_dir: Path) -> Iterator[None]:
    gemini_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(gemini_dir / ".keepalive.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def default_oauth_refresh(
    refresh_token: str, *, client_id: str, client_secret: str, timeout_s: float = 15.0,
) -> Mapping[str, Any]:
    payload = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": client_id, "client_secret": client_secret,
    }).encode("ascii")
    request = urllib.request.Request(
        OAUTH_ENDPOINT, data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        result: object = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("invalid_oauth_response")
    return cast(dict[str, Any], result)


def _credential(token: Mapping[str, Any], name: str) -> str:
    value = token.get(name)
    if isinstance(value, str) and value:
        return value
    return (
        os.environ.get(f"AGY_OAUTH_{name.upper()}")
        or os.environ.get(f"GOOGLE_{name.upper()}") or ""
    )


def _refreshed_token(
    token: Mapping[str, Any], refresh_fn: Callable[..., Mapping[str, Any]],
    now_fn: Callable[[], float],
) -> dict[str, Any]:
    refresh = token.get("refresh_token")
    if not isinstance(refresh, str) or not refresh.strip():
        raise ValueError("refresh_token_missing")
    response = refresh_fn(
        refresh, client_id=_credential(token, "client_id"),
        client_secret=_credential(token, "client_secret"),
    )
    access = response.get("access_token")
    if not isinstance(access, str) or not access.strip():
        raise ValueError("invalid_oauth_response")
    expiry = _expiry(response)
    if expiry is None:
        lifetime = response.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (str, int, float)):
            raise ValueError("invalid_oauth_expiry")
        expiry = now_fn() + float(lifetime)
    if not math.isfinite(expiry) or expiry <= now_fn():
        raise ValueError("invalid_oauth_expiry")
    updated = dict(token)
    updated.update(
        access_token=access, refresh_token=response.get("refresh_token") or refresh,
        token_type=response.get("token_type") or token.get("token_type") or "Bearer",
        expiry=expiry, expiry_date=expiry * 1000.0,
    )
    return updated


def _sync_active(
    slot: str, host_path: Path, target: Path, now: float, threshold_s: float
) -> KeepaliveResult:
    token = _valid_token(host_path)
    expiry = _expiry(token) if token is not None else None
    if token is None or expiry is None or expiry - now <= threshold_s:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="owned_by_host_active_id")
    _atomic_write(target, token)
    return KeepaliveResult(
        KeepaliveStatus.SYNCED, slot, expiry_epoch=expiry, token_path=target
    )


def _maintain_inactive(
    slot: str, target: Path, host_path: Path, threshold_s: float,
    refresh_fn: Callable[..., Mapping[str, Any]], now_fn: Callable[[], float],
) -> KeepaliveResult:
    backup = target.with_name(f"{TOKEN_NAME}.bak")
    token = _valid_token(target)
    recovered = token is None
    if token is None:
        token = _valid_token(backup)
    if token is None:
        token = _valid_token(host_path)
    if token is None:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="token_unavailable")
    expiry = _expiry(token)
    if expiry is not None and expiry - now_fn() > threshold_s:
        if recovered:
            _atomic_write(target, token)
        return KeepaliveResult(
            KeepaliveStatus.FRESH, slot, expiry_epoch=expiry, token_path=target
        )
    updated = _refreshed_token(token, refresh_fn, now_fn)
    _atomic_write(backup, token)
    _atomic_write(target, updated)
    return KeepaliveResult(
        KeepaliveStatus.REFRESHED, slot, expiry_epoch=_expiry(updated), token_path=target,
    )


def ensure_slot_token_fresh(
    slot: str, slot_home: Path, *, auth_root: Path | None = None,
    threshold_s: float = 3000.0, allow_missing_state: bool = False,
    refresh_fn: Callable[..., Mapping[str, Any]] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> KeepaliveResult:
    if not slot or slot in (".", "..") or "/" in slot or "\\" in slot:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="invalid_slot")
    if not math.isfinite(threshold_s) or threshold_s < 0:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="invalid_threshold")
    root = auth_root if auth_root is not None else Path.home() / ".config" / "agy-auth"
    gemini_dir = slot_home / ".gemini"
    target = gemini_dir / TOKEN_NAME
    host_path = root / "profiles" / slot / "token.json"
    try:
        with _slot_lock(gemini_dir):
            active_id = read_active_slot_id(root)
            if active_id is None and not allow_missing_state:
                return KeepaliveResult(
                    KeepaliveStatus.ERROR, slot, reason="active_id_unknown"
                )
            if active_id == slot:
                return _sync_active(slot, host_path, target, now_fn(), threshold_s)
            return _maintain_inactive(
                slot, target, host_path, threshold_s,
                refresh_fn or default_oauth_refresh, now_fn,
            )
    except Exception as exc:
        return KeepaliveResult(
            KeepaliveStatus.ERROR, slot, reason=f"keepalive_failed:{type(exc).__name__}"
        )


def prepare_container_gemini_dir(
    slot_home: Path, *, parent_dir: Path | None = None
) -> Path:
    token = _valid_token(slot_home / ".gemini" / TOKEN_NAME)
    if token is None:
        raise ValueError("token_unavailable")
    sanitized = {
        key: token[key]
        for key in ("access_token", "token_type", "expiry", "expiry_date")
        if key in token
    }
    sanitized.setdefault("token_type", "Bearer")
    sanitized.setdefault("expiry", _expiry(token))
    directory = Path(tempfile.mkdtemp(prefix="agy-gemini-", dir=parent_dir))
    try:
        os.chmod(directory, 0o700)
        _atomic_write(directory / TOKEN_NAME, sanitized)
    except BaseException:
        shutil.rmtree(directory)
        raise
    return directory
