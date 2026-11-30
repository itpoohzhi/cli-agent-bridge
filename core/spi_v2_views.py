from __future__ import annotations

import logging
import sys
from typing import Final

PASSTHROUGH_KIND: Final[str] = "passthrough"


def validate_backends(
    raw: str | None,
    resolved_mode_val: str,
    *,
    logger: logging.Logger | None = None,
) -> tuple[str, ...]:
    if resolved_mode_val == "off":
        return ()
    tokens = tuple(token.strip() for token in (raw or "").split(",") if token.strip())
    if PASSTHROUGH_KIND not in tokens:
        return tokens
    if resolved_mode_val in ("canary", "enforce"):
        sys.stderr.write("spi_v2_config_error: passthrough backend forbidden in canary/enforce\n")
        raise SystemExit(78)
    log = logger or logging.getLogger(__name__)
    log.warning("spi_v2_config_warning: passthrough backend excluded in shadow")
    return tuple(token for token in tokens if token != PASSTHROUGH_KIND)


_EMPTY_FILTERED_SENTINEL: Final[tuple[str, ...]] = ("__spi_v2_none__",)


def parse_allow_spec(raw: str | None) -> tuple[str, ...]:
    tokens = tuple(token.strip() for token in (raw or "").split(",") if token.strip())
    if not tokens:
        return ()
    filtered = tuple(token for token in tokens if token != PASSTHROUGH_KIND)
    return filtered if filtered else _EMPTY_FILTERED_SENTINEL


def backend_selected(backend_id: str, kind: str, allow_spec: tuple[str, ...]) -> bool:
    if kind == PASSTHROUGH_KIND:
        return False
    return not allow_spec or "*" in allow_spec or backend_id in allow_spec


def backend_enabled_for_v2(backend_id: str, kind: str, allow_spec: tuple[str, ...]) -> bool:
    return backend_selected(backend_id, kind, allow_spec)
