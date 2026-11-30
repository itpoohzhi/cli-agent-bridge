from __future__ import annotations

import os
import threading
import time
from typing import Any

from core.spi_v2_canary import canary_pct_from_env, in_canary
from core.spi_v2_models import (
    SYSTEM_FAILURE_TYPES,
    SpiV2ContractViolation,
    TurnResultV1Ext,
)
from core.spi_v2_views import backend_enabled_for_v2, parse_allow_spec
from core.wave2_flags import FLAG_SPI_V2_MODE, resolved_mode


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


class SpiV2Breaker:
    def __init__(self, threshold: int | None = None, window_s: float | None = None) -> None:
        configured_threshold = (
            _env_int("BRIDGE_SPI_V2_BREAKER_THRESHOLD", 5) if threshold is None else threshold
        )
        configured_window = (
            _env_float("BRIDGE_SPI_V2_BREAKER_WINDOW_S", 60.0) if window_s is None else window_s
        )
        self._threshold = max(1, int(configured_threshold))
        self._window_s = max(0.001, float(configured_window))
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._open: set[str] = set()
        self._mapping_failure_total = 0
        self._contract_failure_total = 0

    def is_open(self, backend_id: str) -> bool:
        with self._lock:
            return backend_id in self._open

    def record_failure(self, backend_id: str, exc: BaseException, *, enforce: bool = False) -> bool:
        if not self._countable(exc, enforce):
            return False
        now = time.monotonic()
        with self._lock:
            if backend_id in self._open:
                return True
            cutoff = now - self._window_s
            recent = [stamp for stamp in self._failures.get(backend_id, ()) if stamp >= cutoff]
            recent.append(now)
            self._failures[backend_id] = recent
            if len(recent) >= self._threshold:
                self._open.add(backend_id)
                return True
            return False

    @staticmethod
    def _countable(exc: BaseException, enforce: bool) -> bool:
        if isinstance(exc, SpiV2ContractViolation):
            return enforce
        status = getattr(exc, "status_code", getattr(exc, "status", None))
        is_client_4xx = isinstance(status, int) and 400 <= status < 500
        return not is_client_4xx and isinstance(exc, SYSTEM_FAILURE_TYPES)

    def record_mapping_failure(self, *, enforce: bool) -> None:
        with self._lock:
            if enforce:
                self._contract_failure_total += 1
            else:
                self._mapping_failure_total += 1

    def metrics_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "spi_v2_mapping_failure_total": self._mapping_failure_total,
                "spi_v2_contract_failure_total": self._contract_failure_total,
                "open_backends": sorted(self._open),
            }


def _validate_turn_result_v2(result: Any) -> TurnResultV1Ext:
    state = getattr(result, "state", None)
    rc = getattr(result, "rc", None)
    text = getattr(result, "text", None)
    valid = (
        isinstance(state, str)
        and bool(state)
        and isinstance(rc, int)
        and not isinstance(rc, bool)
        and isinstance(text, str)
    )
    if not valid:
        raise SpiV2ContractViolation("spi_v2_contract_violation")
    return TurnResultV1Ext(legacy=result, adapter_api=2, v2_mapped=True)


def _invoke_legacy_safe(adapter: Any, turn: Any, sse_writer: Any) -> Any:
    execute = getattr(adapter, "execute_turn", None)
    if not callable(execute):
        if getattr(adapter, "adapter_api", 1) == 2:
            raise SpiV2ContractViolation("spi_v2_contract_violation")
        raise AttributeError("adapter missing execute_turn")
    return execute(turn, sse_writer)


def _breaker_of(registry: Any) -> Any:
    return None if registry is None else getattr(registry, "spi_v2_breaker", None)


def _legacy_only(adapter: Any, breaker: Any, backend_id: str) -> bool:
    allow_spec = parse_allow_spec(os.environ.get("BRIDGE_SPI_V2_BACKENDS"))
    kind = str(getattr(adapter, "kind", ""))
    if not backend_enabled_for_v2(backend_id, kind, allow_spec):
        return True
    return breaker is not None and breaker.is_open(backend_id)


def _canary_selected(adapter: Any, turn: Any) -> bool:
    seed = str(getattr(turn, "rid", "") or getattr(turn, "request_id", "") or "")
    return in_canary(
        adapter.id,
        getattr(turn, "model", ""),
        seed,
        canary_pct_from_env(),
    )


def _note_execute_failure(breaker: Any, backend_id: str, exc: BaseException, enforce: bool) -> None:
    if breaker is not None:
        breaker.record_failure(backend_id, exc, enforce=enforce)


def _note_mapping_failure(breaker: Any, backend_id: str, exc: BaseException, enforce: bool) -> None:
    if breaker is None:
        return
    breaker.record_mapping_failure(enforce=enforce)
    if enforce:
        breaker.record_failure(backend_id, exc, enforce=True)


def dispatch(
    adapter: Any, turn: Any, sse_writer: Any, *, registry: Any = None, mode: str | None = None
) -> Any:
    eff_mode = resolved_mode(FLAG_SPI_V2_MODE) if mode is None else mode
    if eff_mode == "off":
        return _invoke_legacy_safe(adapter, turn, sse_writer)
    breaker = _breaker_of(registry)
    backend_id = str(getattr(adapter, "id", ""))
    if _legacy_only(adapter, breaker, backend_id):
        return _invoke_legacy_safe(adapter, turn, sse_writer)
    if eff_mode == "canary" and not _canary_selected(adapter, turn):
        return _invoke_legacy_safe(adapter, turn, sse_writer)
    invoked = False
    try:
        invoked = True
        raw_result = adapter.execute_turn(turn, sse_writer)
    except BaseException as exc:
        if invoked:
            _note_execute_failure(breaker, backend_id, exc, eff_mode == "enforce")
        raise
    try:
        return _validate_turn_result_v2(raw_result)
    except SpiV2ContractViolation as exc:
        enforce = eff_mode == "enforce"
        _note_mapping_failure(breaker, backend_id, exc, enforce)
        if enforce:
            raise SpiV2ContractViolation("spi_v2_contract_violation") from exc
        return raw_result
