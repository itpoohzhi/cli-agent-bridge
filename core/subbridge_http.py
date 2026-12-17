"""HTTP-обёртка саб-моста: барьер `503` для POST, drain-aware health и `close_connection`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any, Protocol

HEALTH_PATHS = ("/health", "/v1/health")

Rejection = tuple[int, dict[str, str], dict[str, Any]]


class HttpGuardLifecycle(Protocol):
    """Минимальный контракт жизненного цикла для HTTP-барьера (без импорта `SubbridgeLifecycle`)."""

    def is_draining(self) -> bool: ...

    def active_count(self) -> int: ...

    def apply_health(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def health_headers(self) -> Mapping[str, str]: ...

    def track_turn(self, path: str = "") -> AbstractContextManager[Rejection | None]: ...


def _reply(h: Any, code: int, headers: Mapping[str, str], body: Any) -> None:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    h.close_connection = True
    h.send_response(code)
    for key, value in {"Content-Type": "application/json", **headers}.items():
        h.send_header(key, value)
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def install_http_guards(life: HttpGuardLifecycle, handler_cls: Any) -> Any:
    """Оборачивает `do_GET`/`do_POST` класса обработчика; keep-alive не держит drain."""
    orig_get, orig_post = handler_cls.do_GET, handler_cls.do_POST

    def do_get(h: Any) -> None:
        try:
            if life.is_draining() and h.path.split("?", 1)[0] in HEALTH_PATHS:
                active = life.active_count()
                payload = life.apply_health({"ok": True, "active": active})
                return _reply(h, 200, life.health_headers(), payload)
            return orig_get(h)
        finally:
            if life.is_draining():
                h.close_connection = True

    def do_post(h: Any) -> None:
        try:
            with life.track_turn(h.path) as rejection:
                if rejection is not None:
                    return _reply(h, *rejection)
                return orig_post(h)
        finally:  # keep-alive не должен держать сервер в drain
            if life.is_draining():
                h.close_connection = True

    handler_cls.do_GET, handler_cls.do_POST = do_get, do_post
    return handler_cls
