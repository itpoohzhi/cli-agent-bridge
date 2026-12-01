"""Read-only ридер non-secret метаданных Codex auth.json (REQ-003, AD-003).

Возвращает только (account_id, plan): сырые токены (id_token, access_token,
refresh_token, OPENAI_API_KEY) никогда не сохраняются в кэше, не возвращаются
и не логируются. Любой сбой чтения/разбора — fail-open (None, None).
"""

from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path
from typing import cast

_AUTH_CLAIM = "https://api.openai.com/auth"


def _default_auth_path() -> Path:
    """auth.json из CODEX_HOME либо ~/.codex; пустой/пробельный CODEX_HOME → ~/.codex."""
    codex_home = (os.environ.get("CODEX_HOME") or "").strip() or str(
        Path.home() / ".codex"
    )
    return Path(codex_home) / "auth.json"


def _as_dict(value: object) -> dict[str, object]:
    """JSON-объект как dict[str, object] (ключи JSON всегда str); не-dict → {}."""
    if isinstance(value, dict):
        return cast("dict[str, object]", value)
    return {}


def _jwt_payload(token: object) -> dict[str, object]:
    """Декодирует 2-й сегмент JWT (base64url с padding, без верификации подписи)."""
    if not isinstance(token, str):
        return {}
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        payload = cast(object, json.loads(base64.urlsafe_b64decode(segment)))
    except Exception:
        return {}
    return _as_dict(payload)


def _first_nonempty_str(*candidates: object) -> str | None:
    """Первая непустая строка среди кандидатов (иначе None)."""
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _extract_metadata(data: object) -> tuple[str | None, str | None]:
    """account_id: tokens.account_id → id_token → access_token; plan: те же JWT."""
    tokens = _as_dict(_as_dict(data).get("tokens"))
    account_id = _first_nonempty_str(tokens.get("account_id"))
    plan: str | None = None
    for name in ("id_token", "access_token"):
        payload = _jwt_payload(tokens.get(name))
        claims = _as_dict(payload.get(_AUTH_CLAIM))
        if account_id is None:
            account_id = _first_nonempty_str(
                claims.get("chatgpt_account_id"), payload.get("chatgpt_account_id")
            )
        if plan is None:
            plan = _first_nonempty_str(
                claims.get("chatgpt_plan_type"), payload.get("chatgpt_plan_type")
            )
        if account_id is not None and plan is not None:
            break
    return account_id, plan


class CodexAuthMetadataCache:
    """Потокобезопасный кэш stat-ключа (mtime_ns, size, ino) → метаданные."""

    def __init__(self, default_path: Path | str | None = None) -> None:
        self._default_path: Path | str | None = default_path
        self._lock: threading.Lock = threading.Lock()
        self._cache: dict[
            Path, tuple[tuple[int, int, int], tuple[str | None, str | None]]
        ] = {}

    def _resolve_path(self, auth_path: Path | str | None) -> Path:
        if auth_path is not None:
            return Path(auth_path)
        if self._default_path is not None:
            return Path(self._default_path)
        return _default_auth_path()

    def get_metadata(
        self, auth_path: Path | str | None = None
    ) -> tuple[str | None, str | None]:
        """Read-only метаданные; при совпадении stat-ключа файл не перечитывается."""
        try:
            path = self._resolve_path(auth_path)
            status = os.stat(path)
            key = (status.st_mtime_ns, status.st_size, status.st_ino)
            with self._lock:
                cached = self._cache.get(path)
                if cached is not None and cached[0] == key:
                    return cached[1]
            data = cast(object, json.loads(path.read_text(encoding="utf-8")))
            metadata = _extract_metadata(data)
            with self._lock:
                self._cache[path] = (key, metadata)
            return metadata
        except Exception:
            return (None, None)


_DEFAULT_CACHE = CodexAuthMetadataCache()


def get_codex_auth_metadata(
    auth_path: Path | str | None = None,
) -> tuple[str | None, str | None]:
    """Singleton-хелпер: один вызов для потребителей (core/telemetry_hooks.py)."""
    return _DEFAULT_CACHE.get_metadata(auth_path)
