"""Отбор бэкендов для SPI v2: всё passthrough-семейство исключается (AD-002)."""

from __future__ import annotations

import logging
import sys
from typing import Final

from core.url_origin_policy import PASSTHROUGH_FAMILY_KINDS

PASSTHROUGH_KIND: Final[str] = "passthrough"  # прежнее имя вида для совместимости


def validate_backends(
    raw: str | None,
    resolved_mode_val: str,
    *,
    logger: logging.Logger | None = None,
) -> tuple[str, ...]:
    """Canary/enforce запрещают passthrough-семейство, shadow — молча исключает его."""
    if resolved_mode_val == "off":
        return ()
    tokens = tuple(token.strip() for token in (raw or "").split(",") if token.strip())
    if not any(token in PASSTHROUGH_FAMILY_KINDS for token in tokens):
        return tokens
    if resolved_mode_val in ("canary", "enforce"):
        sys.stderr.write("spi_v2_config_error: passthrough backend forbidden in canary/enforce\n")
        raise SystemExit(78)
    log = logger or logging.getLogger(__name__)
    log.warning("spi_v2_config_warning: passthrough backend excluded in shadow")
    return tuple(token for token in tokens if token not in PASSTHROUGH_FAMILY_KINDS)


_EMPTY_FILTERED_SENTINEL: Final[tuple[str, ...]] = ("__spi_v2_none__",)


def parse_allow_spec(raw: str | None) -> tuple[str, ...]:
    """Нормализует allow-список; пустой после фильтрации результат — явный sentinel."""
    tokens = tuple(token.strip() for token in (raw or "").split(",") if token.strip())
    if not tokens:
        return ()
    filtered = tuple(token for token in tokens if token not in PASSTHROUGH_FAMILY_KINDS)
    return filtered if filtered else _EMPTY_FILTERED_SENTINEL


def backend_selected(backend_id: str, kind: str, allow_spec: tuple[str, ...]) -> bool:
    """Вид шва из passthrough-семейства никогда не попадает в выборку SPI v2."""
    if kind in PASSTHROUGH_FAMILY_KINDS:
        return False
    return not allow_spec or "*" in allow_spec or backend_id in allow_spec


def backend_enabled_for_v2(backend_id: str, kind: str, allow_spec: tuple[str, ...]) -> bool:
    """Единая точка решения о доступности бэкенда для v2-представлений."""
    return backend_selected(backend_id, kind, allow_spec)
