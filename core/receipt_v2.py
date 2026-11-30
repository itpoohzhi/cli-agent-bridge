from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from core.wave2_flags import (
    FLAG_RECEIPT_ENFORCE_MODE,
    observation_active,
    resolved_mode,
)


def domain_hash(domain: str, payload: Any) -> str:
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("utf-8") + b"\x00" + raw).hexdigest()


class VerifyResult(StrEnum):
    OK = "ok"
    UNVERIFIABLE_LEGACY = "unverifiable_legacy"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class ReceiptV2:
    envelope: Mapping[str, Any]
    digest: str
    schema: str = "receipt/v2"
    source: str = ""


def digest_of(envelope: Mapping[str, Any]) -> str:
    return domain_hash("receipt", envelope)


def seal(envelope: Mapping[str, Any], *, source: str = "") -> ReceiptV2:
    return ReceiptV2(
        envelope=dict(envelope), digest=digest_of(envelope), source=source
    )


def _is_legacy(raw: Mapping[str, Any]) -> bool:
    schema = raw.get("schema")
    if schema is None:
        schema = raw.get("type", "")
    return isinstance(schema, str) and schema in {
        "x_bridge_loss/v2",
        "agy_loss_receipt",
        "agy_loss_receipt/v1",
    }


def _is_ephemeral_salted(raw: Mapping[str, Any]) -> bool:
    value = raw.get("prompt_digest")
    text = value if isinstance(value, str) else ""
    is_hex16 = len(text) == 16 and all(c in "0123456789abcdefABCDEF" for c in text)
    return raw.get("digest_mode") == "salted_hmac" and is_hex16


def _compare(envelope: Any, digest: Any) -> VerifyResult:
    if not isinstance(envelope, dict) or not isinstance(digest, str) or not digest.isascii():
        return VerifyResult.INVALID
    expected = digest_of(envelope)
    return VerifyResult.OK if hmac.compare_digest(digest, expected) else VerifyResult.INVALID


def verify_receipt(raw: Any) -> VerifyResult:
    if raw is None:
        return VerifyResult.UNVERIFIABLE_LEGACY
    if isinstance(raw, ReceiptV2):
        return _compare(raw.envelope, raw.digest)
    if not isinstance(raw, Mapping):
        return VerifyResult.INVALID
    if raw.get("schema") == "receipt/v2":
        return _compare(raw.get("envelope"), raw.get("digest"))
    if _is_legacy(raw):
        if not raw.get("digest") or _is_ephemeral_salted(raw):
            return VerifyResult.UNVERIFIABLE_LEGACY
    return VerifyResult.INVALID


def from_x_bridge_loss(raw: Mapping[str, Any]) -> ReceiptV2:
    return seal(raw, source="x_bridge_loss/v2")


def from_agy_loss_receipt(raw: Mapping[str, Any]) -> ReceiptV2:
    return seal(raw, source="agy_loss_receipt")


class ReceiptMetrics:
    _instance: ClassVar[ReceiptMetrics | None] = None
    _instance_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.normalized_total = 0
        self.verified_total = 0
        self.invalid_total = 0
        self.unverifiable_legacy_total = 0
        self.exported_total = 0
        self.export_disabled_total = 0

    @classmethod
    def instance(cls) -> ReceiptMetrics:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def bump(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                name: getattr(self, name)
                for name in (
                    "normalized_total", "verified_total", "invalid_total",
                    "unverifiable_legacy_total", "exported_total",
                    "export_disabled_total",
                )
            }

    def reset(self) -> None:
        with self._lock:
            for name in (
                "normalized_total", "verified_total", "invalid_total",
                "unverifiable_legacy_total", "exported_total",
                "export_disabled_total",
            ):
                setattr(self, name, 0)


def get_metrics() -> ReceiptMetrics:
    return ReceiptMetrics.instance()


def _normalize(raw: Any, source: str) -> ReceiptV2:
    if isinstance(raw, ReceiptV2):
        return raw
    if raw.get("schema") == "receipt/v2":
        return ReceiptV2(raw.get("envelope"), raw.get("digest"), source=source)
    if source in {"x_bridge_loss", "x_bridge_loss/v2"} or raw.get("schema") == "x_bridge_loss/v2":
        return from_x_bridge_loss(raw)
    return from_agy_loss_receipt(raw)


def _record_result(result: VerifyResult) -> None:
    metric = {
        VerifyResult.OK: "verified_total",
        VerifyResult.INVALID: "invalid_total",
        VerifyResult.UNVERIFIABLE_LEGACY: "unverifiable_legacy_total",
    }[result]
    get_metrics().bump(metric)


def observe(
    raw: Mapping[str, Any] | None, source: str, mode: str | None = None
) -> VerifyResult | None:
    eff_mode = resolved_mode(FLAG_RECEIPT_ENFORCE_MODE) if mode is None else mode
    if eff_mode == "off":
        return None
    metrics = get_metrics()
    if raw is None:
        metrics.bump("unverifiable_legacy_total")
        return VerifyResult.UNVERIFIABLE_LEGACY
    receipt = _normalize(raw, source)
    metrics.bump("normalized_total")
    result = verify_receipt(receipt)
    _record_result(result)
    if observation_active(FLAG_RECEIPT_ENFORCE_MODE):
        metrics.bump("exported_total")
    else:
        metrics.bump("export_disabled_total")
        logging.getLogger(__name__).warning("receipt_shadow_export_disabled")
    return result
