"""Read-only ридер non-secret метаданных Codex auth.json (REQ-003, AD-003, AD-009).

Публичный API: get_codex_auth_metadata -> (account_id, plan) с fail-open (None, None) и
inspect_codex_auth_status -> санитизированный CodexAuthStatus (RISK-004). Сырые токены
(id_token, access_token, refresh_token, OPENAI_API_KEY) не кэшируются, не возвращаются и
не логируются. Из JWT читается только exp (без проверки подписи): статус unknown никогда
не доказывает аутентификацию. Кэш хранит лишь распарсенные метаданные по stat-ключу, а
сравнение exp с now_fn() выполняется на каждом вызове.
"""

from __future__ import annotations

import base64
import json
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import cast

_AUTH_CLAIM = "https://api.openai.com/auth"
_AUTH_FILE_NAME = "auth.json"
_API_KEY_ENV = "OPENAI_API_KEY"
_TOKEN_NAMES = ("id_token", "access_token", "refresh_token")


class CodexAuthState(str, Enum):
    """Санитизированный статус auth: unknown никогда не означает «аутентифицирован»."""

    MISSING = "missing"
    UNREADABLE = "unreadable"
    MALFORMED = "malformed"
    NO_TOKENS = "no_tokens"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CodexAuthStatus:
    """Результат инспекции auth: без сырых токенов (repr/str безопасны)."""

    status: CodexAuthState
    authenticated: bool
    account_plan: tuple[str | None, str | None] = (None, None)
    expires_at: float | None = None


@dataclass(frozen=True)
class _Parsed:
    """Кэшируемые метаданные файла; state=None означает «токены присутствуют»."""

    state: CodexAuthState | None
    account: str | None
    plan: str | None
    has_api_key: bool = False
    exp: float | None = None


_MISSING = _Parsed(CodexAuthState.MISSING, None, None)
_UNREADABLE = _Parsed(CodexAuthState.UNREADABLE, None, None)
_MALFORMED = _Parsed(CodexAuthState.MALFORMED, None, None)


def _default_auth_path() -> Path:
    """auth.json из CODEX_HOME либо ~/.codex; пустой/пробельный CODEX_HOME -> ~/.codex."""
    codex_home = (os.environ.get("CODEX_HOME") or "").strip() or str(
        Path.home() / ".codex"
    )
    return Path(codex_home) / _AUTH_FILE_NAME


def _as_dict(value: object) -> dict[str, object]:
    """JSON-объект как dict[str, object] (ключи JSON всегда str); не-dict -> {}."""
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
    """account_id: tokens.account_id -> id_token -> access_token; plan: те же JWT."""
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


def _coerce_exp(value: object) -> float | None:
    """exp как конечное число секунд epoch; bool/строки/NaN/inf -> None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _token_exp(tokens: dict[str, object]) -> float | None:
    """exp из unverified JWT: access_token приоритетнее id_token."""
    for name in ("access_token", "id_token"):
        exp = _coerce_exp(_jwt_payload(tokens.get(name)).get("exp"))
        if exp is not None:
            return exp
    return None


def _parse(data: dict[str, object]) -> _Parsed:
    """Только non-secret метаданные: наличие токенов/ключа, account, plan, exp."""
    account, plan = _extract_metadata(data)
    tokens = _as_dict(data.get("tokens"))
    has_api_key = _first_nonempty_str(data.get(_API_KEY_ENV)) is not None
    if _first_nonempty_str(*(tokens.get(name) for name in _TOKEN_NAMES)) is None:
        return _Parsed(CodexAuthState.NO_TOKENS, account, plan, has_api_key)
    return _Parsed(None, account, plan, has_api_key, _token_exp(tokens))


def _read_file(path: Path) -> _Parsed:
    """Читает и разбирает auth.json; сбой чтения -> unreadable, разбора -> malformed."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return _UNREADABLE
    except UnicodeDecodeError:
        return _MALFORMED
    try:
        data = cast(object, json.loads(raw))
    except (ValueError, RecursionError):
        return _MALFORMED
    if not isinstance(data, dict):
        return _MALFORMED
    return _parse(cast("dict[str, object]", data))


def _env_api_key_present(env: Mapping[str, str] | None = None) -> bool:
    """OPENAI_API_KEY в окружении (значение не читается дальше проверки наличия)."""
    source = os.environ if env is None else env
    return bool((source.get(_API_KEY_ENV) or "").strip())


def _compose_status(
    parsed: _Parsed, now_fn: Callable[[], float], env: Mapping[str, str] | None = None
) -> CodexAuthStatus:
    """Статус с пересчётом exp <= now_fn() на каждом вызове (RISK-004)."""
    account_plan = (parsed.account, parsed.plan)
    if _env_api_key_present(env) or parsed.has_api_key:
        return CodexAuthStatus(CodexAuthState.UNKNOWN, True, account_plan, parsed.exp)
    if parsed.state is not None:
        return CodexAuthStatus(parsed.state, False, account_plan)
    if parsed.exp is not None and parsed.exp <= now_fn():
        return CodexAuthStatus(CodexAuthState.EXPIRED, False, account_plan, parsed.exp)
    return CodexAuthStatus(CodexAuthState.UNKNOWN, False, account_plan, parsed.exp)


class CodexAuthMetadataCache:
    """Потокобезопасный кэш stat-ключа (mtime_ns, size, ino) -> метаданные."""

    def __init__(self, default_path: Path | str | None = None) -> None:
        self._default_path: Path | str | None = default_path
        self._lock: threading.Lock = threading.Lock()
        self._cache: dict[Path, tuple[tuple[int, int, int], _Parsed]] = {}

    def _resolve_path(self, auth_path: Path | str | None) -> Path:
        if auth_path is not None:
            return Path(auth_path)
        if self._default_path is not None:
            return Path(self._default_path)
        return _default_auth_path()

    def _load(self, path: Path) -> _Parsed:
        """Парсит файл; при совпадении stat-ключа повторного чтения нет."""
        try:
            status = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return _MISSING
        except OSError:
            return _UNREADABLE
        key = (status.st_mtime_ns, status.st_size, status.st_ino)
        with self._lock:
            cached = self._cache.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
        parsed = _read_file(path)
        if parsed.state is not CodexAuthState.UNREADABLE:
            with self._lock:
                self._cache[path] = (key, parsed)
        return parsed

    def get_metadata(
        self, auth_path: Path | str | None = None
    ) -> tuple[str | None, str | None]:
        """Read-only метаданные (account, plan); любой сбой — fail-open (None, None)."""
        try:
            parsed = self._load(self._resolve_path(auth_path))
            return (parsed.account, parsed.plan)
        except Exception:
            return (None, None)

    def inspect(
        self,
        codex_home: Path | str | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
    ) -> CodexAuthStatus:
        """Санитизированный статус; exp сравнивается с now_fn() при каждом вызове."""
        path = (Path(codex_home) / _AUTH_FILE_NAME) if codex_home is not None else self._resolve_path(None)
        return _compose_status(self._load(path), now_fn, env)


_DEFAULT_CACHE = CodexAuthMetadataCache()


def get_codex_auth_metadata(auth_path: Path | str | None = None) -> tuple[str | None, str | None]:
    """Singleton-хелпер: один вызов для потребителей (core/telemetry_hooks.py)."""
    return _DEFAULT_CACHE.get_metadata(auth_path)


def inspect_codex_auth_status(
    codex_home: Path | str | None = None,
    *,
    now_fn: Callable[[], float] = time.time,
    env: Mapping[str, str] | None = None,
) -> CodexAuthStatus:
    """Singleton-хелпер: санитизированный CodexAuthStatus для CODEX_HOME."""
    return _DEFAULT_CACHE.inspect(codex_home, now_fn=now_fn, env=env)
