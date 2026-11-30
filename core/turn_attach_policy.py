from __future__ import annotations

from typing import Any


def register_turn_keys(active_by_key: dict[str, str], turn: Any) -> None:
    if turn.turn_key:
        active_by_key[turn.turn_key] = turn.turn_id
    secondary = getattr(turn, "turn_key_v2", "")
    if secondary:
        active_by_key[secondary] = turn.turn_id


def cleanup_turn_keys(active_by_key: dict[str, str], turn: Any) -> None:
    keys = (turn.turn_key, getattr(turn, "turn_key_v2", ""))
    for key in keys:
        if key and active_by_key.get(key) == turn.turn_id:
            active_by_key.pop(key, None)


def lookup_active_turn_id(
    active_by_key: dict[str, str],
    primary_key: str,
    secondary_key: str | None,
) -> str | None:
    found = active_by_key.get(primary_key)
    if found is not None:
        return found
    if secondary_key:
        return active_by_key.get(secondary_key)
    return None


def close_and_wait_subscriber(sub: Any, timeout_s: float = 0.5) -> bool:
    sub.superseded = True
    sub.close()
    closed_event = getattr(sub, "_closed_event", None)
    if closed_event is None:
        return True
    return bool(closed_event.wait(timeout_s))


def _mark_subscriber_detached(sub: Any) -> None:
    if sub is None:
        return
    if hasattr(sub, "state"):
        sub.state = "DETACHED"
    if hasattr(sub, "status"):
        sub.status = "DETACHED"
    if hasattr(sub, "detached"):
        sub.detached = True


def safe_detach(
    turn: Any,
    subscriber_id: str | None = None,
    *,
    generation: int | None = None,
) -> bool:
    with turn._lock:
        if generation is not None and generation != turn.attach_generation:
            return False
        current_id = getattr(turn, "active_subscriber_id", "")
        if subscriber_id is not None and current_id != subscriber_id:
            return not current_id and getattr(turn, "status", "") == "DETACHED"
        subscriber = getattr(turn, "active_subscriber", None)
        if subscriber is None:
            subscriber = getattr(turn, "subscriber", None)
        _mark_subscriber_detached(subscriber)
        turn.active_subscriber_id = ""
        turn.status = "DETACHED"
        return True
