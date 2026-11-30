from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

if TYPE_CHECKING:
    from core.backend_adapter import TurnResult


class SpiV2ContractViolation(RuntimeError):
    code = "spi_v2_contract_violation"


class SpiV2ConfigError(ValueError):
    """Некорректная конфигурация BRIDGE_SPI_V2_BACKENDS."""


SYSTEM_FAILURE_TYPES: Final[tuple[type[BaseException], ...]] = (
    RuntimeError,
    OSError,
    TimeoutError,
)


@dataclass(frozen=True, slots=True)
class TurnResultV1Ext:
    legacy: TurnResult
    adapter_api: int = 1
    v2_mapped: bool = False
    contract_ok: bool = True
    violation_reason: str = ""


@runtime_checkable
class TransportPort(Protocol):
    id: str
    kind: str
    adapter_api: int

    def execute_turn(self, ctx: Any, sse_writer: Any) -> Any: ...
