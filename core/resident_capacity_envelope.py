"""Типизированный доменный контракт wire-ёмкости `error.capacity/v1`."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Final

CAPACITY_WIRE_VERSION: Final[int] = 1
CAPACITY_REVISION_HEADER: Final[str] = "X-Bridge-Capacity-Revision"
PRECONDITION_HTTP_STATUS: Final[int] = 412
PRECONDITION_ERROR_TYPE: Final[str] = "invalid_request_error"
PRECONDITION_ERROR_CODE: Final[str] = "capacity_revision_changed"
BUSY_HTTP_STATUS: Final[int] = 503
BUSY_ERROR_TYPE: Final[str] = "server_error"
BUSY_ERROR_CODE: Final[str] = "bridge_busy"
OVERFLOW_CAPACITY_WIRE_ENV_KEY: Final[str] = "BRIDGE_OVERFLOW_CAPACITY_WIRE_ENABLED"
_OVERFLOW_CAPACITY_WIRE_CFG_KEY: Final[str] = "overflow_capacity_wire_enabled"
_DEFAULT_BUSY_DETAIL: Final[str] = "lossless transfer slot busy"
_MAX_BUSY_DETAIL_CHARS: Final[int] = 500
_CONFIG_REVISION_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_TRUTHY_FLAGS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSY_FLAGS: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


class CapacityKind(str, Enum):
    """Измерение лимита, вызвавшее отказ по ёмкости wire-контура."""

    WIRE_FRAMES = "wire_frames"
    FRAME_BYTES = "frame_bytes"
    REQUEST_BYTES = "request_bytes"


def _is_strict_int(value: object) -> bool:
    """Проверяет, что значение — строго `int`, а не `bool`."""
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_config_revision(revision: str, *, field_name: str) -> str:
    """Проверяет ревизию конфигурации по строгому allowlist `[A-Za-z0-9._:-]{1,64}`."""
    revision_obj: object = revision
    if not isinstance(revision_obj, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    if _CONFIG_REVISION_RE.fullmatch(revision_obj) is None:
        raise ValueError(f"{field_name} must match [A-Za-z0-9._:-]{{1,64}}")
    return revision_obj


def _validate_delivered_bytes(delivered_bytes: int | None) -> None:
    """Проверяет `delivered_bytes`: `None` (неизвестно) либо `int >= 0`."""
    if delivered_bytes is None:
        return
    if not _is_strict_int(delivered_bytes) or delivered_bytes < 0:
        raise ValueError("delivered_bytes must be None or a non-negative integer")


@dataclass(frozen=True, slots=True)
class CapacityEnvelope:
    """Типизированный конверт переполнения ёмкости (`error.capacity/v1`).

    Поле `delivered_bytes` допускает `None` (неизвестно), строго отличаемый
    от `0` (ничего не доставлено).
    """

    kind: CapacityKind
    required: int
    max_limit: int
    safe_frame_bytes: int
    config_revision: str
    delivered_bytes: int | None = None
    version: int = CAPACITY_WIRE_VERSION

    def __post_init__(self) -> None:
        """Проверяет доменные инварианты всех полей конверта."""
        kind_obj: object = self.kind
        if not isinstance(kind_obj, CapacityKind):
            raise ValueError("kind must be a CapacityKind instance")
        if not _is_strict_int(self.version) or self.version != CAPACITY_WIRE_VERSION:
            raise ValueError(f"version must equal {CAPACITY_WIRE_VERSION}")
        self._validate_limits()
        _validate_config_revision(self.config_revision, field_name="config_revision")

    def _validate_limits(self) -> None:
        """Проверяет числовые границы лимитов и `delivered_bytes`."""
        if not _is_strict_int(self.required) or not _is_strict_int(self.max_limit):
            raise ValueError("required and max_limit must be integers")
        if self.max_limit < 0 or self.required <= self.max_limit:
            raise ValueError("expected required > max_limit >= 0")
        if not _is_strict_int(self.safe_frame_bytes) or self.safe_frame_bytes <= 0:
            raise ValueError("safe_frame_bytes must be a positive integer")
        _validate_delivered_bytes(self.delivered_bytes)

    def to_wire_dict(self) -> dict[str, object]:
        """Сериализует конверт в strict allowlist словарь `error.capacity/v1`."""
        return {
            "version": self.version,
            "kind": self.kind.value,
            "required": self.required,
            "max": self.max_limit,
            "safe_frame_bytes": self.safe_frame_bytes,
            "config_revision": self.config_revision,
            "delivered_bytes": self.delivered_bytes,
        }


def build_precondition_error_wire(
    expected_revision: str,
    actual_revision: str,
) -> tuple[int, dict[str, object]]:
    """Формирует wire-ответ 412 при несовпадении ревизии конфигурации ёмкости."""
    expected = _validate_config_revision(
        expected_revision, field_name="expected_revision"
    )
    actual = _validate_config_revision(
        actual_revision, field_name="actual_revision"
    )
    error: dict[str, object] = {
        "type": PRECONDITION_ERROR_TYPE,
        "code": PRECONDITION_ERROR_CODE,
        "message": (
            f"Capacity configuration revision changed: "
            f"expected {expected}, actual {actual}"
        ),
        "expected_revision": expected,
        "actual_revision": actual,
        "config_revision": actual,
        "header": CAPACITY_REVISION_HEADER,
    }
    return PRECONDITION_HTTP_STATUS, {"error": error}


def build_busy_error_wire(
    detail: str = _DEFAULT_BUSY_DETAIL,
) -> tuple[int, dict[str, object]]:
    """Формирует wire-ответ 503 при занятости слота lossless-передачи."""
    detail_obj: object = detail
    raw_detail = detail_obj.strip() if isinstance(detail_obj, str) else ""
    safe_detail = raw_detail[:_MAX_BUSY_DETAIL_CHARS] or _DEFAULT_BUSY_DETAIL
    error: dict[str, object] = {
        "type": BUSY_ERROR_TYPE,
        "code": BUSY_ERROR_CODE,
        "message": safe_detail,
        "detail": safe_detail,
        "retryable": False,
    }
    return BUSY_HTTP_STATUS, {"error": error}


def _parse_flag_bool(value: object, *, default: bool = False) -> bool:
    """Преобразует булево, целое или строковое значение фичефлага в `bool`."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUTHY_FLAGS:
            return True
        if normalized in _FALSY_FLAGS:
            return False
    return default


def _lookup_dynamic_flag(dynamic_cfg: Mapping[str, object] | None) -> object | None:
    """Извлекает значение флага из динамической конфигурации, если оно задано."""
    if dynamic_cfg is None:
        return None
    for key in (OVERFLOW_CAPACITY_WIRE_ENV_KEY, _OVERFLOW_CAPACITY_WIRE_CFG_KEY):
        if key in dynamic_cfg and dynamic_cfg[key] is not None:
            return dynamic_cfg[key]
    return None


def is_overflow_capacity_wire_enabled(
    env: Mapping[str, str] | None,
    dynamic_cfg: Mapping[str, object] | None = None,
) -> bool:
    """Возвращает True, если включён wire-контракт `error.capacity/v1` (дефолт False)."""
    dynamic_value = _lookup_dynamic_flag(dynamic_cfg)
    if dynamic_value is not None:
        return _parse_flag_bool(dynamic_value, default=False)
    if env is None:
        return False
    raw_env = env.get(OVERFLOW_CAPACITY_WIRE_ENV_KEY)
    if raw_env is None:
        return False
    return _parse_flag_bool(raw_env, default=False)
