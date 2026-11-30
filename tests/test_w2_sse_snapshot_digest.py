from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.sse_snapshot_digest import (
    DigestAction,
    SseSnapshotChain,
    evaluate_snapshot_restore,
)
from core.turn_snapshot_codec import SnapshotCodecHooks, build_turn_snapshot


def v2_snapshot(seq: int = 4) -> dict:
    return {
        "snapshot_format_version": 2,
        "sse_snapshot_digest": {"seq": seq, "digest": "abc"},
    }


class SseSnapshotDigestTests(unittest.TestCase):
    def test_k8_cell_1_exact_match(self) -> None:
        decision = evaluate_snapshot_restore(
            v2_snapshot(4), 4, mode="enforce", grace=False
        )
        self.assertEqual(decision.action, DigestAction.OK)
        self.assertFalse(decision.is_poison)

    def test_k8_cells_2_and_3_missing_digest(self) -> None:
        snapshot = {"snapshot_format_version": 2}
        grace = evaluate_snapshot_restore(
            snapshot, 4, mode="enforce", grace=True
        )
        poison = evaluate_snapshot_restore(
            snapshot, 4, mode="enforce", grace=False
        )
        self.assertEqual(grace.action, DigestAction.STALE_REBASELINE)
        self.assertEqual(grace.metric, "legacy_missing_digest")
        self.assertFalse(grace.is_poison)
        self.assertEqual(poison.action, DigestAction.POISON_QUARANTINE)
        self.assertTrue(poison.is_poison)

    def test_k8_cell_4_legacy_and_off_period_rebaseline(self) -> None:
        for grace, metric in (
            (True, "legacy_missing_digest"),
            (False, "off_period_rebaseline_total"),
        ):
            with self.subTest(grace=grace):
                decision = evaluate_snapshot_restore(
                    {"snapshot_format_version": 1},
                    4,
                    mode="enforce",
                    grace=grace,
                )
                self.assertEqual(decision.action, DigestAction.STALE_REBASELINE)
                self.assertEqual(decision.metric, metric)
                self.assertFalse(decision.is_poison)

    def test_k8_cell_5_stale_sequence(self) -> None:
        stale = evaluate_snapshot_restore(
            v2_snapshot(2), 4, mode="enforce", grace=True
        )
        poison = evaluate_snapshot_restore(
            v2_snapshot(2), 4, mode="enforce", grace=False
        )
        self.assertEqual(stale.action, DigestAction.STALE_REBASELINE)
        self.assertFalse(stale.is_poison)
        self.assertEqual(poison.action, DigestAction.POISON_QUARANTINE)
        self.assertTrue(poison.is_poison)

    def test_k8_cell_6_snapshot_ahead_appends(self) -> None:
        decision = evaluate_snapshot_restore(
            v2_snapshot(7), 4, mode="enforce", grace=False
        )
        self.assertEqual(decision.action, DigestAction.APPEND)
        self.assertFalse(decision.is_poison)

    def test_k8_cell_7_off_and_shadow(self) -> None:
        off = evaluate_snapshot_restore({}, 3, mode="off", chain_valid=False)
        shadow = evaluate_snapshot_restore({}, 3, mode="shadow", chain_valid=False)
        mismatch = evaluate_snapshot_restore(
            v2_snapshot(3), 3, mode="shadow", chain_valid=False
        )
        self.assertEqual(off.action, DigestAction.OK)
        self.assertEqual(shadow.action, DigestAction.OK)
        self.assertFalse(off.is_poison)
        self.assertEqual(mismatch.action, DigestAction.STALE_REBASELINE)
        self.assertEqual(mismatch.metric, "sse_digest_shadow_mismatch_total")
        self.assertFalse(mismatch.is_poison)

    def test_digest_mismatch_is_poison_in_enforce(self) -> None:
        decision = evaluate_snapshot_restore(
            v2_snapshot(4), 4, mode="enforce", grace=True, chain_valid=False
        )
        self.assertEqual(decision.action, DigestAction.POISON_QUARANTINE)
        self.assertEqual(decision.reason, "digest_mismatch")
        self.assertTrue(decision.is_poison)

    def test_chain_eviction_anchor_and_verification(self) -> None:
        events = [(1, "delta", "a"), (2, "delta", "b"), (3, "done", {"ok": True})]
        chain = SseSnapshotChain()
        digests = [chain.append(*event) for event in events]
        self.assertTrue(chain.verify_against_events(events))
        chain.on_evict(3)
        state = chain.to_dict()
        self.assertEqual(state["base_seq"], 2)
        self.assertEqual(state["base_digest"], digests[1])
        self.assertEqual(state["seq"], 3)
        self.assertTrue(chain.verify_against_events(events[2:]))
        self.assertFalse(
            chain.verify_against_events([(3, "done", {"ok": False})])
        )
        chain.on_evict(4)
        self.assertTrue(chain.verify_against_events([]))

    def _turn(self, chain: SseSnapshotChain) -> SimpleNamespace:
        buffer = SimpleNamespace(
            get_reasoning_text=lambda: "reason",
            get_content_text=lambda: "content",
            error=None,
            tool_calls=[],
            usage={"input": 1},
            oldest_available_seq=1,
            last_seq=1,
        )
        return SimpleNamespace(
            _lock=threading.RLock(), buffer=buffer, result=None,
            turn_id="t1", turn_key="legacy", rid="r1", model="m",
            backend="b", status="ACTIVE", created_at=1.0, updated_at=2.0,
            _liveness_snapshot=None, owner_token_hash="owner",
            owner_salt_fingerprint="", sse_snapshot_chain=chain,
            _extra_snapshot_fields={
                "custom_future_key": {"keep": True},
                "receipt_v2": {"digest": "r"},
                "turn_key_v2": "v2:key",
            },
        )

    def test_snapshot_v2_is_independent_and_preserves_extra_keys(self) -> None:
        chain = SseSnapshotChain()
        chain.append(1, "delta", "x")
        hooks = SnapshotCodecHooks(lambda value: value, lambda: "salt", dict)
        with patch("core.turn_snapshot_codec.resolved_mode", return_value="shadow"):
            snap = build_turn_snapshot(
                self._turn(chain), hooks, scrub_secrets=False, include_owner_hash=False
            )
        self.assertEqual(snap["schema_version"], "1.0")
        self.assertEqual(snap["snapshot_format_version"], 2)
        self.assertEqual(snap["sse_snapshot_digest"]["seq"], 1)
        self.assertEqual(snap["custom_future_key"], {"keep": True})
        self.assertEqual(snap["receipt_v2"], {"digest": "r"})
        self.assertEqual(snap["turn_key_v2"], "v2:key")

    def test_snapshot_off_does_not_write_or_erase_markers(self) -> None:
        turn = self._turn(SseSnapshotChain())
        turn._extra_snapshot_fields["snapshot_format_version"] = 2
        turn._extra_snapshot_fields["sse_snapshot_digest"] = {"seq": 9}
        hooks = SnapshotCodecHooks(lambda value: value, lambda: "salt", dict)
        with patch("core.turn_snapshot_codec.resolved_mode", return_value="off"):
            snap = build_turn_snapshot(
                turn, hooks, scrub_secrets=False, include_owner_hash=False
            )
        self.assertEqual(snap["snapshot_format_version"], 2)
        self.assertEqual(snap["sse_snapshot_digest"], {"seq": 9})
        fresh = self._turn(SseSnapshotChain())
        fresh._extra_snapshot_fields = {}
        with patch("core.turn_snapshot_codec.resolved_mode", return_value="off"):
            snap_fresh = build_turn_snapshot(fresh, hooks, scrub_secrets=False, include_owner_hash=False)
        self.assertNotIn("snapshot_format_version", snap_fresh)
        self.assertNotIn("sse_snapshot_digest", snap_fresh)

    def test_invalid_seq_string_triggers_missing_digest_policy(self) -> None:
        bad = {"snapshot_format_version": 2, "sse_snapshot_digest": {"digest": "abc", "seq": "bad"}}
        dec = evaluate_snapshot_restore(bad, 0, mode="enforce", grace=False)
        self.assertEqual(dec.action, DigestAction.POISON_QUARANTINE)
        self.assertTrue(dec.is_poison)
        ok_str = {"snapshot_format_version": 2, "sse_snapshot_digest": {"digest": "abc", "seq": "3"}}
        dec2 = evaluate_snapshot_restore(ok_str, 3, mode="enforce", grace=False)
        self.assertEqual(dec2.action, DigestAction.OK)
        bad_bool = {"snapshot_format_version": 2, "sse_snapshot_digest": {"digest": "abc", "seq": True}}
        self.assertEqual(evaluate_snapshot_restore(bad_bool, 0, mode="enforce", grace=False).action, DigestAction.POISON_QUARANTINE)
        chain = SseSnapshotChain()
        chain.append(1, "delta", "x")
        self.assertIs(chain.verify_against_events([(0, "delta", "x")]), False)

    def test_snapshot_owner_hash_error_scrub_and_empty_chain(self) -> None:
        turn = self._turn(None)
        turn.buffer.error = {"msg": "secret"}
        turn.owner_salt_fingerprint = ""
        hooks = SnapshotCodecHooks(lambda value: f"masked:{value}", lambda: "salt_fp", dict)
        with patch("core.turn_snapshot_codec.resolved_mode", return_value="shadow"):
            snap = build_turn_snapshot(turn, hooks, scrub_secrets=True, include_owner_hash=True)
            snap_raw = build_turn_snapshot(turn, hooks, scrub_secrets=False, include_owner_hash=False)
        self.assertEqual(snap["error"], {"msg": "masked:secret"})
        self.assertEqual(snap_raw["error"], {"msg": "secret"})
        self.assertEqual(snap["owner_salt_fingerprint"], "salt_fp")
        self.assertNotIn("sse_snapshot_digest", snap)
        with patch("core.turn_snapshot_codec.resolved_mode", return_value="shadow"):
            snap_empty = build_turn_snapshot(self._turn(SseSnapshotChain()), hooks, scrub_secrets=False, include_owner_hash=False)
            half_chain = SimpleNamespace(seq=0, digest="abc", to_dict=lambda: {"seq": 0, "digest": "abc"})
            snap_half = build_turn_snapshot(self._turn(half_chain), hooks, scrub_secrets=False, include_owner_hash=False)
        self.assertNotIn("sse_snapshot_digest", snap_empty)
        self.assertEqual(snap_half["sse_snapshot_digest"], {"seq": 0, "digest": "abc"})


if __name__ == "__main__":
    unittest.main()
