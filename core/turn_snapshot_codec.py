from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from core.sse_snapshot_digest import FLAG_SSE_DIGEST_MODE, resolved_mode


@dataclass(frozen=True, slots=True)
class SnapshotCodecHooks:
    mask_fn: Callable[[str], str]
    salt_fp_fn: Callable[[], str]
    redact_fn: Callable[[Mapping[str, Any]], dict[str, Any]]


def _snapshot_text(turn: Any, scrub_secrets: bool, mask_fn: Callable[[str], str]) -> tuple[str, str]:
    reasoning = turn.buffer.get_reasoning_text()
    content = turn.buffer.get_content_text()
    if not content and turn.result is not None and turn.result.text:
        content = turn.result.text
    if not reasoning and turn.result is not None and turn.result.reasoning:
        reasoning = turn.result.reasoning
    if scrub_secrets:
        reasoning = mask_fn(reasoning)
        content = mask_fn(content)
    return reasoning, content


def _snapshot_error(turn: Any, scrub: bool, mask_fn: Callable[[str], str]) -> Any:
    error = turn.buffer.error
    if error is None or not scrub:
        return error
    return {k: mask_fn(v) if isinstance(v, str) else v for k, v in error.items()}


def _base_snapshot(
    turn: Any, scrub_secrets: bool, mask_fn: Callable[[str], str]
) -> dict[str, Any]:
    reasoning, content = _snapshot_text(turn, scrub_secrets, mask_fn)
    tool_calls = list(turn.buffer.tool_calls)
    if not tool_calls and turn.result is not None and turn.result.tool_calls:
        tool_calls = [asdict(tc) for tc in turn.result.tool_calls]
    return {
        "schema_version": "1.0",
        "turn_id": turn.turn_id,
        "turn_key": turn.turn_key,
        "rid": turn.rid,
        "model": turn.model,
        "backend": turn.backend,
        "status": turn.status.lower(),
        "state": turn.status,
        "created_at": turn.created_at,
        "updated_at": turn.updated_at,
        "oldest_available_seq": turn.buffer.oldest_available_seq,
        "last_seq": turn.buffer.last_seq,
        "reasoning_content": reasoning,
        "content": content,
        "tool_calls": tool_calls,
        "usage": dict(turn.buffer.usage),
        "error": _snapshot_error(turn, scrub_secrets, mask_fn),
        **({"liveness": turn._liveness_snapshot.to_wire()} if turn._liveness_snapshot else {}),
    }


def _apply_digest_markers(snap: dict[str, Any], turn: Any) -> None:
    if resolved_mode(FLAG_SSE_DIGEST_MODE) == "off":
        return
    snap["snapshot_format_version"] = 2
    chain = getattr(turn, "sse_snapshot_chain", None)
    if chain is None:
        chain = getattr(turn.buffer, "sse_snapshot_chain", None)
    active = chain is not None and (
        getattr(chain, "seq", 0) or getattr(chain, "digest", "")
    )
    if active:
        snap["sse_snapshot_digest"] = chain.to_dict()


def build_turn_snapshot(
    turn: Any,
    hooks: SnapshotCodecHooks,
    *,
    scrub_secrets: bool = True,
    include_owner_hash: bool = False,
) -> dict[str, Any]:
    with turn._lock:
        snap = _base_snapshot(turn, scrub_secrets, hooks.mask_fn)
        snap.update(dict(getattr(turn, "_extra_snapshot_fields", {})))
        _apply_digest_markers(snap, turn)
        if include_owner_hash:
            snap["owner_token_hash"] = turn.owner_token_hash
            snap["owner_salt_fingerprint"] = turn.owner_salt_fingerprint or hooks.salt_fp_fn()
            return snap
        return hooks.redact_fn(snap)
