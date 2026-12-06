"""Серверный владелец execution-сервиса и ограниченной chat-аутентификации."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import urlsplit

from core.exec_profile_config import ExecProfileConfigStore
from core.exec_profile_sessions import ExecBusyError, ExecSessionRegistry, ExecTurnLease
from core.exec_profile_types import (
    ERR_EXEC_BUSY,
    ERR_EXEC_LEASE_REVOKED,
    ExecConfigSnapshot,
    ExecGrant,
    ExecPlan,
)
from core.http_accept import AdmissionBudget, ConnectionTracker


def is_chat_auth_path(path: str) -> bool:
    """Разрешает только chat-маршруты с необязательным одним provider-префиксом."""
    try:
        parsed = urlsplit(path)
    except ValueError:
        return False
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return False
    parts = parsed.path.split("/")
    if not parts or parts[0] != "":
        return False
    route = parts[1:]
    if route in (["chat", "completions"], ["v1", "chat", "completions"]):
        return True
    return (
        len(route) in (5, 6)
        and route[:2] == ["v1", "providers"]
        and bool(route[2])
        and route[3:] in (["chat", "completions"], ["v1", "chat", "completions"])
    )


class ExecProfileService:
    """Хранит конфигурацию и RAM-разрешения одного экземпляра HTTP-сервера."""

    def __init__(
        self,
        config: ExecProfileConfigStore | None = None,
        sessions: ExecSessionRegistry | None = None,
    ) -> None:
        self._config: ExecProfileConfigStore = (
            config if config is not None else ExecProfileConfigStore()
        )
        self._sessions: ExecSessionRegistry = (
            sessions if sessions is not None else ExecSessionRegistry()
        )
        self._lock: threading.Lock = threading.Lock()
        self._snapshot: ExecConfigSnapshot | None = None
        self._limits: tuple[int, int, float] | None = None
        self._acquiring: int = 0

    def is_enabled(self, environ: Mapping[str, str] | None = None) -> bool:
        return self._config.is_enabled(environ)

    def load_snapshot(
        self, environ: Mapping[str, str] | None = None
    ) -> ExecConfigSnapshot:
        """Сериализует публикацию эпохи со своевременным отзывом старых tickets."""
        with self._lock:
            snap = self._config.load_snapshot(environ=environ)
            previous = self._snapshot
            if not snap.enabled or not snap.valid:
                _ = self._sessions.revoke_all("disabled_or_invalid_config")
            elif previous is None or snap.generation != previous.generation:
                _ = self._sessions.revoke_stale(snap.generation)
            self._snapshot = snap
            return snap

    def authenticate_grant_key(
        self, token: str, path: str, environ: Mapping[str, str] | None = None
    ) -> tuple[bool, str | None, ExecGrant | None]:
        if not token or not is_chat_auth_path(path) or not self.is_enabled(environ):
            return False, None, None
        snap, principal, grant = self.resolve_principal_grant(token, environ)
        if not snap.valid:
            return False, None, None
        return grant is not None, principal, grant

    def resolve_principal_grant(
        self, token: str, environ: Mapping[str, str] | None = None
    ) -> tuple[ExecConfigSnapshot, str | None, ExecGrant | None]:
        snap = self.load_snapshot(environ)
        principal, grant = (
            self._config.lookup_grant(snap, token) if token else (None, None)
        )
        return snap, principal, grant

    def _configure_registry(self, snap: ExecConfigSnapshot) -> ExecSessionRegistry:
        """Меняет лимиты только после дренирования, без доступа к полям registry."""
        limits = (snap.max_active_leases, snap.max_cwd_waiters, snap.cwd_wait_timeout_s)
        if limits != self._limits:
            if self._acquiring or self._sessions.active_leases_snapshot():
                raise ExecBusyError(ERR_EXEC_BUSY)
            self._sessions = ExecSessionRegistry(
                max_active_leases=snap.max_active_leases,
                max_cwd_waiters=snap.max_cwd_waiters,
                cwd_wait_timeout_s=snap.cwd_wait_timeout_s,
            )
            self._limits = limits
        return self._sessions

    def acquire_lease(
        self,
        plan: ExecPlan,
        *,
        wait_timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ExecTurnLease:
        snap = self.load_snapshot()
        with self._lock:
            if (
                self._snapshot is not snap
                or not snap.enabled
                or not snap.valid
                or plan.config_generation != snap.generation
            ):
                raise RuntimeError(ERR_EXEC_LEASE_REVOKED)
            registry = self._configure_registry(snap)
            self._acquiring += 1
        try:
            lease = registry.acquire(
                plan, wait_timeout_s=wait_timeout_s, cancel_event=cancel_event
            )
            try:
                if not self.revalidate_lease(lease):
                    raise RuntimeError(ERR_EXEC_LEASE_REVOKED)
                return lease
            except BaseException:
                registry.release(lease)
                raise
        finally:
            with self._lock:
                self._acquiring -= 1

    def revalidate_lease(
        self, lease: ExecTurnLease, environ: Mapping[str, str] | None = None
    ) -> bool:
        snap = self.load_snapshot(environ)
        return self._sessions.verify_ticket(
            lease, snap.generation, feature_enabled=snap.enabled and snap.valid
        )

    def release_lease(self, lease: ExecTurnLease) -> None:
        self._sessions.release(lease)

    def revoke_all(self, reason: str) -> int:
        with self._lock:
            return self._sessions.revoke_all(reason)

    @property
    def sessions(self) -> ExecSessionRegistry:
        return self._sessions


@dataclass(init=False, repr=False, eq=False)
class ServerRuntime:
    """Объявляет поля, устанавливаемые фасадом на экземпляре Server."""

    _listener_close_lock: threading.Lock
    _listener_closed: bool
    _connections: ConnectionTracker
    _admission_budget: AdmissionBudget
    _exec_profiles: ExecProfileService


class _TokenCache(Protocol):
    def is_valid(self, token: str) -> bool: ...


def initialize_server_runtime(
    server: ServerRuntime,
    conn_cls: Callable[[], ConnectionTracker],
    budget_cls: Callable[[], AdmissionBudget],
) -> None:
    """Устанавливает прежние владельцы listener/admission и execution-сервис."""
    setattr(server, "_listener_close_lock", threading.Lock())
    setattr(server, "_listener_closed", False)
    setattr(server, "_connections", conn_cls())
    setattr(server, "_admission_budget", budget_cls())
    setattr(server, "_exec_profiles", ExecProfileService())


def get_exec_service(handler: object) -> ExecProfileService | None:
    service: object = getattr(getattr(handler, "server", None), "_exec_profiles", None)
    return service if isinstance(service, ExecProfileService) else None


def is_request_authorized(
    handler: BaseHTTPRequestHandler,
    token_cache: _TokenCache,
    extract_token_fn: Callable[[BaseHTTPRequestHandler], str],
) -> bool:
    """Сохраняет старую auth, расширяя только chat-входы операторскими грантами."""
    token = extract_token_fn(handler)
    if token_cache.is_valid(token):
        return True
    service = get_exec_service(handler)
    return (
        service is not None and service.authenticate_grant_key(token, handler.path)[0]
    )
