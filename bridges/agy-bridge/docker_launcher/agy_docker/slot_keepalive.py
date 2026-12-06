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

from .contracts import _real_home
from .oauth_client import oauth_opener, resolve_oauth_client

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


def _default_auth_root(real_home: Path | None = None) -> Path:
    raw_root = (
        os.environ.get("ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR", "").strip()
        or os.environ.get("AGY_AUTH_ROOT", "").strip()
    )
    home = real_home or _real_home(os.environ)
    return Path(raw_root) if raw_root else home / ".config" / "antigravity-account-switch"


def _inner_token(token: Mapping[str, Any]) -> Mapping[str, Any]:
    inner = token.get("token")
    return inner if isinstance(inner, Mapping) else token


def _wrap_updated(orig: Mapping[str, Any], inner: dict[str, Any]) -> dict[str, Any]:
    return {**dict(orig), "token": inner} if isinstance(orig.get("token"), Mapping) else inner


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
        return cast(dict[str, Any], value) if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        pass
    return None


def read_active_slot_id(auth_root: Path) -> str | None:
    state = _read_json(auth_root / "state.json")
    active_id = state.get("active_id") if state is not None else None
    return active_id if isinstance(active_id, str) and active_id.strip() else None


def _expiry_value(key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("invalid_expiry")
    if key == "expiry" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
            return parsed.timestamp()
    result = float(value)
    return result / 1000.0 if key == "expiry_date" and result > 1e12 else result


def _expiry(token: Mapping[str, Any]) -> float | None:
    inner = _inner_token(token)
    for key in ("expiry", "expiry_date"):
        try:
            result = _expiry_value(key, inner.get(key))
            if math.isfinite(result):
                return result
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    return None


def _sanitized_token(token: Mapping[str, Any]) -> dict[str, Any]:
    inner = _inner_token(token)
    sanitized = {
        key: inner[key] for key in ("access_token", "token_type", "expiry", "expiry_date")
        if key in inner
    }
    sanitized.setdefault("token_type", "Bearer")
    sanitized.setdefault("expiry", _expiry(inner))
    if isinstance(token.get("token"), Mapping):
        exported = {k: token[k] for k in ("auth_method", "id_token_email") if k in token}
        exported["token"] = sanitized
        return exported
    return sanitized


def sanitize_token_bytes(raw: bytes) -> bytes:
    token: object = json.loads(raw.decode("utf-8"))
    if not isinstance(token, dict):
        raise ValueError("invalid_token")
    sanitized = _sanitized_token(cast(dict[str, Any], token))
    return (json.dumps(sanitized, allow_nan=False) + "\n").encode("utf-8")


def _valid_token(path: Path) -> dict[str, Any] | None:
    token = _read_json(path)
    if token is None:
        return None
    inner = _inner_token(token)
    access = inner.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    return token if _expiry(inner) is not None else None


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
    request = urllib.request.Request(OAUTH_ENDPOINT, data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    with oauth_opener(OAUTH_ENDPOINT).open(request, timeout=timeout_s) as response:
        result: object = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("invalid_oauth_response")
    return cast(dict[str, Any], result)


def _refreshed_token(token: Mapping[str, Any], refresh_fn: Callable[..., Mapping[str, Any]],
    now_fn: Callable[[], float], auth_root: Path | None = None, real_home: Path | None = None,
) -> dict[str, Any]:
    inner = _inner_token(token)
    refresh = inner.get("refresh_token")
    if not isinstance(refresh, str) or not refresh.strip():
        raise ValueError("refresh_token_missing")
    cid, csec = resolve_oauth_client(token, auth_root, real_home=real_home)
    response = refresh_fn(refresh, client_id=cid, client_secret=csec)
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
    updated_inner = dict(inner)
    updated_inner.update(
        access_token=access, refresh_token=response.get("refresh_token") or refresh,
        token_type=response.get("token_type") or inner.get("token_type") or "Bearer",
    )
    if isinstance(token.get("token"), Mapping):
        updated_inner.update(
            expiry=datetime.fromtimestamp(expiry, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            expires_in=response.get("expires_in", int(expiry - now_fn())),
        )
    else:
        updated_inner.update(expiry=expiry, expiry_date=expiry * 1000.0)
    return _wrap_updated(token, updated_inner)


def _sync_active(slot: str, host_path: Path, target: Path, now: float, threshold_s: float) -> KeepaliveResult:
    token = _valid_token(host_path)
    expiry = _expiry(token) if token is not None else None
    if token is None or expiry is None or expiry - now <= threshold_s:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="owned_by_host_active_id")
    _atomic_write(target, token)
    return KeepaliveResult(KeepaliveStatus.SYNCED, slot, expiry_epoch=expiry, token_path=target)


def _maintain_inactive(
    slot: str, target: Path, host_path: Path, threshold_s: float,
    callbacks: tuple[
        Callable[..., Mapping[str, Any]], Callable[[], float], Path | None, Path | None],
) -> KeepaliveResult:
    refresh_fn, now_fn, auth_root, real_home = callbacks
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
        return KeepaliveResult(KeepaliveStatus.FRESH, slot, expiry_epoch=expiry, token_path=target)
    updated = _refreshed_token(token, refresh_fn, now_fn, auth_root, real_home)
    _atomic_write(backup, token)
    _atomic_write(target, updated)
    return KeepaliveResult(
        KeepaliveStatus.REFRESHED, slot, expiry_epoch=_expiry(updated), token_path=target)


def ensure_slot_token_fresh(
    slot: str, slot_home: Path, *, auth_root: Path | None = None,
    real_home: Path | None = None, **options: Any,
) -> KeepaliveResult:
    threshold_s = options.pop("threshold_s", 3000.0)
    allow_missing_state = options.pop("allow_missing_state", False)
    refresh_fn = options.pop("refresh_fn", None) or default_oauth_refresh
    now_fn = options.pop("now_fn", time.time)
    if options:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(options))}")
    if not slot or slot in (".", "..") or "/" in slot or "\\" in slot:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="invalid_slot")
    if not math.isfinite(threshold_s) or threshold_s < 0:
        return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="invalid_threshold")
    root = auth_root if auth_root is not None else _default_auth_root(real_home)
    gemini_dir = slot_home / ".gemini"
    target = gemini_dir / TOKEN_NAME
    host_path = root / "profiles" / slot / "token.json"
    try:
        with _slot_lock(gemini_dir):
            active_id = read_active_slot_id(root)
            if active_id is None and not allow_missing_state:
                return KeepaliveResult(KeepaliveStatus.ERROR, slot, reason="active_id_unknown")
            if active_id == slot:
                return _sync_active(slot, host_path, target, now_fn(), threshold_s)
            return _maintain_inactive(
                slot, target, host_path, threshold_s, (refresh_fn, now_fn, root, real_home))
    except Exception as exc:
        return KeepaliveResult(
            KeepaliveStatus.ERROR, slot, reason=f"keepalive_failed:{type(exc).__name__}")


def prepare_container_gemini_dir(slot_home: Path, *, parent_dir: Path | None = None) -> Path:
    token = _valid_token(slot_home / ".gemini" / TOKEN_NAME)
    if token is None:
        raise ValueError("token_unavailable")
    exported = _sanitized_token(token)
    directory = Path(tempfile.mkdtemp(prefix="agy-gemini-", dir=parent_dir))
    try:
        os.chmod(directory, 0o700)
        _atomic_write(directory / TOKEN_NAME, exported)
    except BaseException:
        shutil.rmtree(directory)
        raise
    return directory
