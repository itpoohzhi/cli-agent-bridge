from __future__ import annotations

# Идемпотентная привязка INFO-телеметрии к существующему sink моста без эскалации до WARNING.
from collections.abc import Callable
import logging

_MARKER_ATTR = "_bridge_telemetry_sink"


class _SinkHandler(logging.Handler):
    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__(level=logging.INFO)
        self._sink = sink
        setattr(self, _MARKER_ATTR, True)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sink(self.format(record))
        except Exception:  # pragma: no cover - логгер не должен ронять запрос
            self.handleError(record)


def configure_info_logger(logger_name: str, sink: Callable[[str], None]) -> logging.Logger:
    """Изолирует логгер (вкл. INFO/WARNING/ERROR) в `sink` серверного рантайма без root WARNING."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        if getattr(existing, _MARKER_ATTR, False):
            logger.removeHandler(existing)
    logger.addHandler(_SinkHandler(sink))
    return logger


RESIDENT_INFO_LOGGERS: tuple[str, ...] = (
    "adapters.agy_runtime",
    "adapters.agy_turn_resume",
    "adapters.stdio_drivers.agy_pool_eligibility",
    "adapters.stdio_drivers.agy_pool_session",
    "adapters.stdio_drivers.agy_stream_driver",
    "adapters.agy_live_bridge",
    "core.turn_phase_span",
    "core.stdio_resident.codex_commentary_policy",
    "core.agy_prompt_tool_compactor",
    "core.tool_emulation",
)


def configure_resident_info_loggers(
    sink: Callable[[str], None],
) -> tuple[logging.Logger, ...]:
    """Направляет INFO-логи возобновления, пула, кадров и live-моста AGY в общий журнал."""
    return tuple(configure_info_logger(name, sink) for name in RESIDENT_INFO_LOGGERS)


__all__ = (
    "RESIDENT_INFO_LOGGERS",
    "configure_info_logger",
    "configure_resident_info_loggers",
)
