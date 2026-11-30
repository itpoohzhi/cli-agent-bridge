from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from core.turn_attach_policy import (
    cleanup_turn_keys,
    close_and_wait_subscriber,
    lookup_active_turn_id,
    register_turn_keys,
    safe_detach,
)
from core.turn_key_v2 import V2_PREFIX, compute_turn_key_v2, resolve


class TurnDedupB13Tests(unittest.TestCase):
    def test_compute_turn_key_v2_is_canonical_and_deterministic(self) -> None:
        first = compute_turn_key_v2({"b": 2, "a": "δ"})
        second = compute_turn_key_v2({"a": "δ", "b": 2})
        self.assertEqual(first, second)
        self.assertTrue(first.startswith(V2_PREFIX))
        self.assertEqual(len(first), len(V2_PREFIX) + 64)

    def test_resolve_modes_and_premigration_restore(self) -> None:
        payload = {"model": "m", "prompt": "p"}
        v2_key = compute_turn_key_v2(payload)
        self.assertEqual(resolve("legacy", payload, "off"), ("legacy", None))
        self.assertEqual(resolve("legacy", payload, "shadow"), ("legacy", v2_key))
        self.assertEqual(resolve("legacy", payload, "enforce"), (v2_key, "legacy"))
        self.assertEqual(resolve("legacy", None, "enforce"), ("legacy", None))

    def test_dual_index_registration_and_lookup(self) -> None:
        turn = SimpleNamespace(
            turn_id="turn-1", turn_key="legacy", turn_key_v2="v2:abc"
        )
        index: dict[str, str] = {}
        register_turn_keys(index, turn)
        self.assertEqual(index, {"legacy": "turn-1", "v2:abc": "turn-1"})
        self.assertEqual(lookup_active_turn_id(index, "legacy", None), "turn-1")
        self.assertEqual(lookup_active_turn_id(index, "missing", "v2:abc"), "turn-1")
        self.assertIsNone(lookup_active_turn_id(index, "missing", None))

    def test_cleanup_is_atomic_for_every_terminal_lifecycle_path(self) -> None:
        for lifecycle in ("complete", "cancel", "abandon", "drain"):
            with self.subTest(lifecycle=lifecycle):
                turn = SimpleNamespace(
                    turn_id="turn-1", turn_key="legacy", turn_key_v2="v2:abc"
                )
                index = {"legacy": "turn-1", "v2:abc": "turn-1", "other": "t2"}
                cleanup_turn_keys(index, turn)
                self.assertEqual(index, {"other": "t2"})
                cleanup_turn_keys(index, turn)
                self.assertEqual(index, {"other": "t2"})

    def test_cleanup_does_not_remove_replaced_generation(self) -> None:
        old = SimpleNamespace(turn_id="old", turn_key="legacy", turn_key_v2="v2:key")
        index = {"legacy": "new", "v2:key": "new"}
        cleanup_turn_keys(index, old)
        self.assertEqual(index, {"legacy": "new", "v2:key": "new"})

    def test_close_and_wait_marks_subscriber_superseded(self) -> None:
        closed = threading.Event()

        class Subscriber:
            def __init__(self) -> None:
                self.superseded = False
                self.close_calls = 0
                self._closed_event = closed

            def close(self) -> None:
                self.close_calls += 1
                self._closed_event.set()

        subscriber = Subscriber()
        self.assertTrue(close_and_wait_subscriber(subscriber, 0.5))
        self.assertTrue(subscriber.superseded)
        self.assertEqual(subscriber.close_calls, 1)

    def test_close_and_wait_honors_timeout(self) -> None:
        subscriber = SimpleNamespace(
            superseded=False,
            close=lambda: None,
            _closed_event=threading.Event(),
        )
        self.assertFalse(close_and_wait_subscriber(subscriber, 0.001))
        self.assertTrue(subscriber.superseded)

    def _attached_turn(self) -> SimpleNamespace:
        subscriber = SimpleNamespace(state="ATTACHED", detached=False)
        return SimpleNamespace(
            _lock=threading.RLock(),
            attach_generation=2,
            active_subscriber_id="new-subscriber",
            active_subscriber=subscriber,
            status="ATTACHED",
        )

    def test_stale_finally_cannot_detach_new_subscriber(self) -> None:
        turn = self._attached_turn()
        detached = safe_detach(turn, "old-subscriber", generation=1)
        self.assertIs(detached, False)
        self.assertEqual(turn.status, "ATTACHED")
        self.assertEqual(turn.active_subscriber_id, "new-subscriber")
        self.assertEqual(turn.active_subscriber.state, "ATTACHED")
        self.assertFalse(turn.active_subscriber.detached)

    def test_generation_mismatch_alone_cannot_detach(self) -> None:
        turn = self._attached_turn()
        self.assertIs(
            safe_detach(turn, "new-subscriber", generation=1), False
        )
        self.assertEqual(turn.status, "ATTACHED")

    def test_matching_generation_detaches_and_is_idempotent(self) -> None:
        turn = self._attached_turn()
        self.assertTrue(safe_detach(turn, "new-subscriber", generation=2))
        self.assertEqual(turn.status, "DETACHED")
        self.assertEqual(turn.active_subscriber_id, "")
        self.assertEqual(turn.active_subscriber.state, "DETACHED")
        self.assertTrue(turn.active_subscriber.detached)
        self.assertTrue(safe_detach(turn, "new-subscriber", generation=2))

    def test_close_ready_and_cleanup_non_matching_owner(self) -> None:
        ev = threading.Event()
        ready = SimpleNamespace(superseded=False, close=ev.set, _closed_event=ev)
        self.assertIs(close_and_wait_subscriber(ready, 0.05), True)
        no_ev = SimpleNamespace(superseded=False, close=lambda: None)
        self.assertIs(close_and_wait_subscriber(no_ev, 0.05), True)
        active = {"k1": "other-turn"}
        cleanup_turn_keys(active, SimpleNamespace(turn_key="k1", turn_id="t1"))
        self.assertEqual(active, {"k1": "other-turn"})


if __name__ == "__main__":
    unittest.main()
