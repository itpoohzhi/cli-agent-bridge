"""Pure history baseline policy for legacy session continuation."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.hot_session_policy import ProjectedMessage, encode_length_prefixed


@dataclass(frozen=True, slots=True)
class HistorySnapshot:
    non_system_count: int
    digest: str


@dataclass(frozen=True, slots=True)
class HistoryDivergenceDecision:
    diverged: bool
    reason: str


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _non_system(messages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        m
        for m in messages
        if str(m.get("role") or "user").strip().lower() not in ("system", "developer")
    ]


def _digest(messages: Sequence[Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for message in messages:
        content = message.get("content")
        projected = ProjectedMessage(
            str(message.get("role") or "user").strip().lower() or "user",
            content if isinstance(content, str) else _canonical(content),
            str(message.get("name") or ""),
            str(message.get("tool_call_id") or ""),
            _canonical(message.get("tool_calls") or []),
        )
        digest.update(
            encode_length_prefixed(
                (
                    projected.role,
                    projected.text,
                    projected.name,
                    projected.tool_call_id,
                    projected.tool_calls_canonical,
                )
            )
        )
    return digest.hexdigest()


def compute_legacy_history_snapshot(
    messages: Sequence[Mapping[str, Any]],
) -> HistorySnapshot:
    non_system = _non_system(messages)
    return HistorySnapshot(len(non_system), _digest(non_system))


def evaluate_legacy_history_divergence(
    messages: Sequence[Mapping[str, Any]], stored_count: int, stored_digest: str
) -> HistoryDivergenceDecision:
    if stored_count <= 0 or not stored_digest:
        return HistoryDivergenceDecision(False, "no_baseline")
    non_system = _non_system(messages)
    if len(non_system) < stored_count:
        return HistoryDivergenceDecision(True, "history_shrunk")
    try:
        matches = hmac.compare_digest(_digest(non_system[:stored_count]), stored_digest)
    except TypeError:
        return HistoryDivergenceDecision(False, "no_baseline")
    if len(non_system) == stored_count:
        return HistoryDivergenceDecision(
            True, "history_not_advanced" if matches else "history_rewritten"
        )
    return HistoryDivergenceDecision(
        not matches, "append_only_match" if matches else "prefix_diverged"
    )
