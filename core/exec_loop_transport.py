"""Агент-агностическая обёртка CLI server-loop с подавлением встроенных инструментов."""

# pyright: strict

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import threading
from typing import Final

from core.exec_loop_types import LoopSinkProtocol

DEFAULT_CLI_CODER_MAX_SLOTS: Final[int] = 20
DEFAULT_CLI_RSS_WATERMARK_BYTES: Final[int] = 512 * 1024 * 1024
SUPPRESSED_SLOT_PROFILE: Final[str] = "tools-suppressed"


class CliTransportBusyError(RuntimeError):
    """Свободных CLI-слотов нет или превышен порог RSS (503 busy)."""


@dataclass(frozen=True, slots=True)
class CliTransportPolicy:
    """Лимиты ёмкости и принудительного подавления встроенных CLI-инструментов."""

    max_slots: int = DEFAULT_CLI_CODER_MAX_SLOTS
    rss_watermark_bytes: int = DEFAULT_CLI_RSS_WATERMARK_BYTES
    slot_profile: str = SUPPRESSED_SLOT_PROFILE
    suppress_builtin_tools: bool = True


def enforce_suppressed_cli_request(
    request: Mapping[str, object],
    policy: CliTransportPolicy | None = None,
) -> dict[str, object]:
    """Принудительно отключает встроенные инструменты и нативный режим CLI-адаптера."""
    active = policy or CliTransportPolicy()
    sanitized = dict(request)
    sanitized["slot_profile"] = active.slot_profile
    sanitized["suppress_builtin_tools"] = True
    sanitized["agent_tools"] = False
    sanitized["emulate_tools"] = True
    return sanitized


def enforce_suppressed_cli_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Проставляет заголовок подавления встроенных инструментов без передачи секретов."""
    result = dict(headers)
    result["X-Slot-Profile"] = SUPPRESSED_SLOT_PROFILE
    result["X-Suppress-Builtin-Tools"] = "1"
    return result


class CliSlotGate:
    """Ограничивает одновременные CLI server-loop ходы и проверяет порог RSS."""

    def __init__(
        self,
        *,
        rss_reader: Callable[[], int] | None = None,
        on_busy: Callable[[], None] | None = None,
    ) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._rss_reader: Callable[[], int] | None = rss_reader
        self._on_busy: Callable[[], None] | None = on_busy

    def active_count(self, protocol: str) -> int:
        with self._lock:
            return self._active.get(protocol, 0)

    def reset(self) -> None:
        with self._lock:
            self._active.clear()

    @contextmanager
    def acquire(self, protocol: str, policy: CliTransportPolicy) -> Generator[None]:
        """Атомарно резервирует слот протокола; при нехватке/RSS немедленно отказывает."""
        if self._rss_reader is not None and self._rss_reader() > policy.rss_watermark_bytes:
            if self._on_busy is not None:
                self._on_busy()
            raise CliTransportBusyError("cli_rss_watermark_exceeded")
        with self._lock:
            used = self._active.get(protocol, 0)
            if used >= policy.max_slots:
                if self._on_busy is not None:
                    self._on_busy()
                raise CliTransportBusyError("cli_coder_slots_busy")
            self._active[protocol] = used + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._active.get(protocol, 1) - 1
                if remaining <= 0:
                    self._active.pop(protocol, None)
                else:
                    self._active[protocol] = remaining


class CliServerLoopTransport:
    """Однократная обёртка CLI-адаптера для ExecLoopRunner (0 retry/failover)."""

    def __init__(
        self,
        protocol: str,
        adapter_call: Callable[[Mapping[str, object], bytes, Mapping[str, str], LoopSinkProtocol], None],
        *,
        policy: CliTransportPolicy | None = None,
        gate: CliSlotGate | None = None,
    ) -> None:
        if not protocol:
            raise ValueError("protocol_required")
        self._protocol: str = protocol
        self._adapter_call = adapter_call
        self._policy: CliTransportPolicy = policy or CliTransportPolicy()
        self._gate: CliSlotGate = gate or CliSlotGate()

    @property
    def protocol(self) -> str:
        return self._protocol

    @property
    def policy(self) -> CliTransportPolicy:
        return self._policy

    def invoke(
        self,
        request: Mapping[str, object],
        raw_body: bytes,
        headers: Mapping[str, str],
        sink: LoopSinkProtocol,
    ) -> None:
        """Выполняет ровно один подавленный ход под защитой слота и порога RSS."""
        safe_request = enforce_suppressed_cli_request(request, self._policy)
        safe_headers = enforce_suppressed_cli_headers(headers)
        with self._gate.acquire(self._protocol, self._policy):
            self._adapter_call(safe_request, raw_body, safe_headers, sink)
