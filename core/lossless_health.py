"""Формирование безопасной секции `lossless` для снимка здоровья адаптера (O(1), без I/O)."""

from __future__ import annotations

from core.lossless_contracts import DEFAULT_MAX_CHUNKS, DEFAULT_SAFE_FRAME_BYTES
from core.lossless_transfer_runtime import get_default_transfer_coordinator

__all__ = ("build_lossless_health_section",)


def build_lossless_health_section(snap: object) -> dict[str, object]:
    """Собирает JSON-сериализуемую секцию `lossless` из снимка конфигурации и счётчиков без I/O."""
    lossless: object = getattr(snap, "lossless", None)
    counters = get_default_transfer_coordinator().counters_snapshot()
    return {
        "max_chunks": getattr(lossless, "max_chunks", DEFAULT_MAX_CHUNKS),
        "safe_frame_bytes": getattr(lossless, "safe_frame_bytes", DEFAULT_SAFE_FRAME_BYTES),
        "config_revision": getattr(snap, "lossless_config_revision", ""),
        "chunk_framing_enabled": bool(getattr(snap, "chunk_framing_enabled", True)),
        "strict_rollout_enabled": bool(getattr(snap, "lossless_strict_rollout_enabled", False)),
        "ready": bool(getattr(snap, "lossless_ready", True)),
        "error": str(getattr(snap, "lossless_error", "")),
        "max_chunks_source": str(getattr(snap, "lossless_max_chunks_source", "default")),
        "active_transfers": counters.active_transfers,
        "admitted_total": counters.admitted_total,
        "busy_rejected_total": counters.busy_rejected_total,
        "precondition_rejected_total": counters.precondition_rejected_total,
        "capacity_rejected_total": counters.capacity_rejected_total,
        "aborted_total": counters.aborted_total,
        "completed_total": counters.completed_total,
    }
