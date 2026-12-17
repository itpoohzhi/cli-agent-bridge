"""L1-тесты Wave 14b: ограниченный `_epochs` (LRU) без повторного использования токенов."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(AGY_BRIDGE_DIR) not in sys.path:
    sys.path.append(str(AGY_BRIDGE_DIR))

from agy_runtime import auth_generation as ag  # noqa: E402
from agy_runtime.persistent_worker_config import compute_env_digest  # noqa: E402

_QUOTA_ERR = {"err": "Individual quota reached for this account"}
_OTHERS = 270


class TestEpochsBounded(unittest.TestCase):
    def setUp(self) -> None:
        ag.reset_auth_generation_state()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(ag.reset_auth_generation_state)
        env = mock.patch.dict(os.environ, {"AGY_AUTH_QUOTA_BUMP_COOLDOWN_S": "60"})
        env.start()
        self.addCleanup(env.stop)

    def _home(self, name: str, with_file: bool = False) -> Path:
        home = Path(self._tmp.name) / name
        home.mkdir()
        if with_file:
            path = home / ag.AUTH_RELPATHS[0]
            path.parent.mkdir(parents=True)
            path.write_bytes(b"x")
        return home

    def _bump_others(self, prefix: str) -> None:
        for i in range(_OTHERS):
            ag.bump_auth_epoch(self._home(f"{prefix}{i}"), "evict")

    def test_epochs_bounded_lru_and_no_token_reuse_on_eviction(self) -> None:
        home_0 = self._home("home_0", with_file=True)
        tok_0 = ag.auth_generation_token(home_0)
        self.assertEqual(ag.bump_auth_epoch(home_0, "quota"), 1)
        tok_1 = ag.auth_generation_token(home_0)
        self.assertNotEqual(tok_0, tok_1)
        self._bump_others("home_x")
        tracker = ag._TRACKER
        self.assertLessEqual(len(tracker._epochs), 256)
        self.assertNotIn(ag._home_key(home_0), tracker._epochs)
        self.assertNotEqual(ag.current_auth_epoch(home_0), 0)  # F-001: tombstone, не откат
        self.assertNotEqual(ag.auth_generation_token(home_0), tok_0)
        ep_after = ag.bump_auth_epoch(home_0, "quota")
        self.assertGreater(ep_after, 1)
        tok_after = ag.auth_generation_token(home_0)
        self.assertNotIn(tok_after, (tok_0, tok_1))

    def test_untouched_home_token_and_digest_unchanged_across_other_evictions(self) -> None:
        empty = self._home("untouched_empty")
        files = self._home("untouched_files", with_file=True)
        snap = {h: (ag.auth_generation_token(h), compute_env_digest("plan", True, str(h))) for h in (empty, files)}
        self.assertEqual(snap[empty][0], "")
        self._bump_others("home_x")
        self.assertGreaterEqual(ag._TRACKER._evicted_epoch_floor, 1)
        for home, before in snap.items():
            self.assertEqual(ag.current_auth_epoch(home), 0)
            self.assertEqual((ag.auth_generation_token(home), compute_env_digest("plan", True, str(home))), before)

    def test_4353_home_tombstone_overflow_prevents_aba_even_without_files(self) -> None:
        h_files, h_absent = self._home("h_files", with_file=True), self._home("h_absent")
        snap = {h: (ag.auth_generation_token(h), compute_env_digest("plan", True, str(h))) for h in (h_files, h_absent)}
        self.assertEqual(snap[h_absent][0], "")
        for home in snap:
            ag.bump_auth_epoch(home, "quota")
        for i in range(4353):
            ag.bump_auth_epoch(self._home(f"ovf_{i}"), "evict")
        tracker = ag._TRACKER
        self.assertGreaterEqual(tracker._tombstone_overflow_floor, 1)
        for home, (tok_0, digest_0) in snap.items():
            self.assertNotIn(ag._home_key(home), tracker._epochs)
            self.assertNotIn(ag._tkey(ag._home_key(home)), tracker._tombstones)
            self.assertGreaterEqual(ag.current_auth_epoch(home), 1)
            self.assertNotEqual(ag.auth_generation_token(home), tok_0)
            self.assertNotEqual(compute_env_digest("plan", True, str(home)), digest_0)
        self.assertLessEqual(len(tracker._epochs), 256)
        self.assertLessEqual(len(tracker._records), 256)
        self.assertLessEqual(len(tracker._tombstones), 4096)

    def test_cooldown_does_not_suppress_evicted_home_reactivation(self) -> None:
        homes = [self._home(f"h{i}") for i in range(257)]
        with mock.patch("time.monotonic", return_value=1000.0):
            for home in homes[:256]:
                ag.bump_auth_epoch(home, "quota")
            self.assertEqual(ag.current_auth_epoch(homes[0]), 1)  # закрепляет h0
            ag.bump_auth_epoch(homes[256], "quota")  # вытесняет h1 из _epochs
            tracker = ag._TRACKER
            self.assertNotIn(ag._home_key(homes[1]), tracker._epochs)
            tok_h1 = ag.auth_generation_token(homes[1])  # tombstone epoch=1
            self.assertNotEqual(tok_h1, "")
            ep = ag.bump_auth_epoch(homes[1], "quota")  # тот же stat_fp, < 60s
            self.assertGreater(ep, 1)
            self.assertNotEqual(ag.auth_generation_token(homes[1]), tok_h1)
            self.assertLessEqual(len(tracker._epochs), 256)
            self.assertLessEqual(len(tracker._records), 256)

    def test_tombstones_bounded_and_store_no_raw_paths(self) -> None:
        tracker = ag._TRACKER
        for i in range(ag._MAX_TOMBSTONES + 300):
            tracker._epochs[f"/raw/path/{i}"] = 1
            if len(tracker._epochs) > 256:
                tracker._evict_oldest_locked()
        self.assertLessEqual(len(tracker._tombstones), ag._MAX_TOMBSTONES)
        self.assertTrue(all(isinstance(k, bytes) and len(k) == 12 for k in tracker._tombstones))

    def test_active_home_stays_pinned_and_isolated_during_other_evictions(self) -> None:
        home_a = self._home("home_a")
        self.assertEqual(ag.bump_auth_epoch(home_a, "quota"), 1)
        for i in range(_OTHERS):
            ag.bump_auth_epoch(self._home(f"other_{i}"), "evict")
            self.assertEqual(ag.current_auth_epoch(home_a), 1)  # LRU-касание
        self.assertLessEqual(len(ag._TRACKER._epochs), 256)
        self.assertEqual(ag.current_auth_epoch(home_a), 1)
        self.assertEqual(ag.current_auth_epoch(), _OTHERS + 1)


if __name__ == "__main__":
    unittest.main()
