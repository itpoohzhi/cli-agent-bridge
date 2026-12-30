import math
import threading
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from core.stdio_resident.retention_contract import (
    Capability,
    LifecycleStop,
    RetentionPolicy,
)

RetentionMode = Literal["off", "shadow", "live"]


@dataclass(frozen=True, slots=True)
class PreTurnVeto:
    allowed: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.allowed) is not bool:
            raise TypeError("pre_turn_veto_allowed_must_be_bool")


@dataclass(frozen=True, slots=True)
class RawCursorObservation:
    driver_id: str
    wire_session_id: str
    wire_turn_id: str
    before_cursor: str
    after_cursor: str
    terminal_confirmed: bool
    history_head_matches: bool = False
    source: Literal["passive", "rpc"] = "passive"


@dataclass(frozen=True, slots=True)
class ResetObservation:
    driver_id: str
    old_resource_id: str
    new_resource_id: str
    ack_ok: bool
    resource_distinct: bool


@dataclass(frozen=True, slots=True)
class ProbeReceipts:
    resumable_cursor_proven: bool = False
    fresh_reset_proven: bool = False


@dataclass(frozen=True, slots=True)
class DriverTurnContext:
    driver_id: str
    ephemeral: bool
    zero_canon: bool
    mcp_active: bool
    lifecycle_stop: LifecycleStop | None = None


def _driver_key(driver_id: str) -> str:
    if not (key := driver_id.strip().lower()):
        raise ValueError("empty_driver_id")
    return key


def _parse_bool(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


def _positive_int(value: str | None) -> int | None:
    if isinstance(value, str) and value.strip().isdecimal():
        with suppress(ValueError):
            return int(value) or None
    return None


def _positive_float(value: str | None) -> float | None:
    if isinstance(value, str) and "_" not in value:
        with suppress(ValueError):
            number = float(value)
            return number if number > 0 and math.isfinite(number) else None
    return None


@dataclass(frozen=True, slots=True)
class RetentionConfig:
    driver_id: str
    mode: RetentionMode = "off"
    allow_thinking_only: bool = False
    fresh_reset_enabled: bool = False
    resumable_cursor_enabled: bool = False
    revert_enabled: bool = False
    max_output_tokens: int | None = None
    max_non_answer_streak: int | None = None
    rpc_timeout_s: float | None = None
    config_error: str | None = None

    def effective_capabilities(self, receipts: ProbeReceipts) -> frozenset[Capability]:
        if self.mode != "live" or not self.allow_thinking_only or self.config_error is not None:
            return frozenset()
        caps: set[Capability] = set()
        if self.resumable_cursor_enabled and receipts.resumable_cursor_proven:
            caps.add(Capability.RESUMABLE_CURSOR)
        if self.fresh_reset_enabled and receipts.fresh_reset_proven:
            caps.add(Capability.FRESH_RESET)
        return frozenset(caps)

    def to_policy(self, receipts: ProbeReceipts) -> RetentionPolicy | None:
        tokens, streak = self.max_output_tokens, self.max_non_answer_streak
        if tokens is None or streak is None or self.config_error is not None:
            return None
        return RetentionPolicy(
            allow_thinking_only=self.allow_thinking_only,
            max_output_tokens=tokens,
            max_non_answer_streak=streak,
            capabilities=self.effective_capabilities(receipts),
        )

    @classmethod
    def for_driver(
        cls, driver_id: str, env: Mapping[str, str],
        *, receipts: ProbeReceipts | None = None,
    ) -> "RetentionConfig":
        del receipts  # Proofs are evaluated at policy construction, not configuration load.
        key = _driver_key(driver_id)
        prefix = f"RETENTION_{driver_id.strip().upper().replace('-', '_')}_"

        def flag(name: str) -> bool:
            return _parse_bool(env.get(prefix + name))

        shadow, live = flag("SHADOW"), flag("LIVE")
        tokens = _positive_int(env.get(prefix + "MAX_OUTPUT_TOKENS"))
        streak = _positive_int(env.get(prefix + "MAX_NON_ANSWER_STREAK"))
        timeout = _positive_float(env.get(prefix + "RPC_TIMEOUT_S"))
        mode: RetentionMode = "off"
        error: str | None = None
        if shadow and live:
            error = "shadow_live_conflict"
        elif shadow:
            mode = "shadow"
        elif live and (tokens is None or streak is None or timeout is None):
            error = "limits_unset"
        elif live:
            mode = "live"
        return cls(
            driver_id=key,
            mode=mode,
            allow_thinking_only=mode != "off" and flag("ALLOW_THINKING_ONLY"),
            fresh_reset_enabled=mode == "live" and flag("FRESH_RESET"),
            resumable_cursor_enabled=mode == "live" and flag("RESUMABLE_CURSOR"),
            revert_enabled=mode == "live" and flag("REVERT"),
            max_output_tokens=tokens,
            max_non_answer_streak=streak,
            rpc_timeout_s=timeout,
            config_error=error,
        )


@runtime_checkable
class DriverSyncPort(Protocol):
    driver_id: str

    def pre_turn_veto(self, ctx: DriverTurnContext) -> PreTurnVeto: ...
    def allowed_capabilities(
        self, ctx: DriverTurnContext, configured: frozenset[Capability]
    ) -> frozenset[Capability]: ...
    def validate_cursor_observation(
        self, obs: RawCursorObservation
    ) -> tuple[bool, str]: ...
    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]: ...
    def on_keep_fresh_only(self, handle_id: str) -> bool: ...


class DriverSyncRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ports: dict[str, DriverSyncPort] = {}

    def register(self, port: DriverSyncPort, *, replace: bool = False) -> None:
        key = _driver_key(port.driver_id)
        with self._lock:
            if key in self._ports and not replace:
                raise ValueError(f"duplicate_driver_id:{key}")
            self._ports[key] = port

    def get(self, driver_id: str) -> DriverSyncPort | None:
        key = _driver_key(driver_id)
        with self._lock:
            return self._ports.get(key)

    def registered_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._ports))

    def unregister(self, driver_id: str) -> None:
        key = _driver_key(driver_id)
        with self._lock:
            self._ports.pop(key, None)
