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
            self._sink(record.getMessage())
        except Exception:  # pragma: no cover - логгер не должен ронять запрос
            self.handleError(record)


def configure_info_logger(logger_name: str, sink: Callable[[str], None]) -> logging.Logger:
    """Настраивает логгер на запись INFO в `sink` без дублирования хендлеров и без root WARNING."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for existing in list(logger.handlers):
        if getattr(existing, _MARKER_ATTR, False):
            logger.removeHandler(existing)
    logger.addHandler(_SinkHandler(sink))
    return logger
