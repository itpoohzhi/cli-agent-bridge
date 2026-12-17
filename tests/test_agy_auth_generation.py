"""L1-тесты REQ-004/AD-004: opaque auth-generation токен и cooldown-bounded quota epoch."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(AGY_BRIDGE_DIR) not in sys.path:
    sys.path.append(str(AGY_BRIDGE_DIR))

from agy_runtime import auth_generation as ag  # noqa: E402
from agy_runtime.long_session_config import classify_cloud_mode  # noqa: E402
from agy_runtime.persistent_standby_pool import StandbyProfileKey  # noqa: E402
from agy_runtime.persistent_worker_config import compute_env_digest  # noqa: E402
from agy_runtime.zero_canon_profile import (  # noqa: E402
    agy_gemini_files,
    sync_agy_gemini_files,
)
from core.stdio_resident.types import SlotAffinityKey  # noqa: E402

_COOLDOWN_ENV = "AGY_AUTH_QUOTA_BUMP_COOLDOWN_S"
_QUOTA_ERR = {"err": "Individual quota reached for this account"}
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        ag.reset_auth_generation_state()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(ag.reset_auth_generation_state)
        self.home = str(Path(self._tmp.name) / "home")
        Path(self.home).mkdir()
        env = mock.patch.dict(os.environ, {_COOLDOWN_ENV: "60"})
        env.start()
        self.addCleanup(env.stop)

    def put(self, rel: str, payload: bytes = b"x", home: str = "") -> Path:
        path = Path(home or self.home) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path


class TestRelpathsParity(unittest.TestCase):
    def test_relpaths_match_zero_canon_profile(self) -> None:
        base = Path("/h")
        pairs = agy_gemini_files(
            base / ".gemini",
            base / ".gemini" / "antigravity-cli",
            base / ".gemini",
            base / ".gemini" / "antigravity-cli",
        )
        derived = tuple(str((src).relative_to(base)) for src, _dst in pairs)
        self.assertEqual(len(ag.AUTH_RELPATHS), 7)
        self.assertEqual(ag.AUTH_RELPATHS, derived)


class TestToken(_Base):
    def test_no_files_epoch_zero_gives_empty_token_and_baseline_digest(self) -> None:
        self.assertEqual(ag.auth_generation_token(self.home), "")
        self.assertEqual(ag.auth_generation_token(None), "")
        self.assertEqual(ag.auth_generation_token(""), "")
        env = {"AGY_DIRECT": "1"}
        raw = f"mode=plan|zc=1|home={self.home}|cfg=|net={classify_cloud_mode(env)}"
        expected = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        self.assertEqual(
            compute_env_digest("plan", True, self.home, launch_env=env), expected
        )

    def test_any_auth_file_changes_token_and_digest(self) -> None:
        for rel in ag.AUTH_RELPATHS:
            with self.subTest(rel=rel):
                with tempfile.TemporaryDirectory() as tmp:
                    before = compute_env_digest("plan", True, tmp)
                    self.put(rel, b"a", home=tmp)
                    token = ag.auth_generation_token(tmp)
                    self.assertRegex(token, _HEX16)
                    after = compute_env_digest("plan", True, tmp)
                    self.assertNotEqual(before, after)
                    self.put(rel, b"abc", home=tmp)  # другой size
                    self.assertNotEqual(ag.auth_generation_token(tmp), token)

    def test_mtime_change_changes_token(self) -> None:
        path = self.put(ag.AUTH_RELPATHS[0], b"same")
        first = ag.auth_generation_token(self.home)
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.assertNotEqual(ag.auth_generation_token(self.home), first)

    def test_token_never_reads_contents(self) -> None:
        path = self.put(ag.AUTH_RELPATHS[2], b"secret-token-value")
        path.chmod(0o000)
        self.addCleanup(path.chmod, 0o600)

        def _boom(*_a: object, **_k: object) -> None:
            raise AssertionError("auth contents must not be read")

        with (
            mock.patch("builtins.open", _boom),
            mock.patch.object(Path, "open", _boom),
            mock.patch.object(Path, "read_bytes", _boom),
            mock.patch.object(Path, "read_text", _boom),
        ):
            token = ag.auth_generation_token(self.home)
            ag.bump_auth_epoch(home=self.home, reason="t")
        self.assertRegex(token, _HEX16)

    def test_token_hides_paths_and_contents(self) -> None:
        self.put(ag.AUTH_RELPATHS[0], b"secret-token-value")
        token = ag.auth_generation_token(self.home)
        self.assertNotIn("secret", token)
        self.assertNotIn(self.home, token)

    def test_bump_without_files_makes_token_nonempty_until_reset(self) -> None:
        ag.bump_auth_epoch(home=self.home, reason="t")
        self.assertRegex(ag.auth_generation_token(self.home), _HEX16)
        ag.reset_auth_generation_state()
        self.assertEqual(ag.auth_generation_token(self.home), "")


class TestQuotaDetection(unittest.TestCase):
    def test_string_markers(self) -> None:
        self.assertTrue(ag.is_quota_exhausted("Error: Individual Quota Reached"))
        self.assertTrue(ag.is_quota_exhausted("got QUOTA_EXHAUSTED upstream"))
        self.assertFalse(ag.is_quota_exhausted("all good"))

    def test_mapping_markers(self) -> None:
        self.assertTrue(ag.is_quota_exhausted({"state": " Capacity_Exhausted "}))
        self.assertTrue(ag.is_quota_exhausted(_QUOTA_ERR))
        self.assertTrue(ag.is_quota_exhausted({"err": "boom quota_exhausted"}))
        self.assertFalse(ag.is_quota_exhausted({"state": "ok", "err": None}))
        self.assertFalse(ag.is_quota_exhausted({}))


class TestCooldownEpoch(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.clock = [1000.0]
        fake = SimpleNamespace(monotonic=lambda: self.clock[0])
        patch = mock.patch.object(ag, "time", fake)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = self.put(ag.AUTH_RELPATHS[0], b"one")

    def note(self, out: dict[str, object] | None = None) -> int:
        return ag.note_turn_outcome(out or _QUOTA_ERR, home=self.home)

    def test_non_quota_outcome_does_not_bump(self) -> None:
        self.assertEqual(ag.note_turn_outcome({"state": "ok"}, home=self.home), 0)
        self.assertEqual(ag.current_auth_epoch(), 0)

    def test_cooldown_dedups_same_fingerprint(self) -> None:
        self.assertEqual([self.note() for _ in range(3)], [1, 1, 1])
        self.assertEqual(ag.current_auth_epoch(), 1)

    def test_distinct_homes_with_identical_metadata_do_not_share_cooldown(self) -> None:
        home_a, home_b = (Path(self._tmp.name) / n for n in ("home_a", "home_b"))
        home_a.mkdir()
        home_b.mkdir()
        self.assertEqual(ag._stat_fp(home_a), ag._stat_fp(home_b))
        note = lambda h: ag.note_turn_outcome(_QUOTA_ERR, home=h)  # noqa: E731
        self.assertEqual(note(home_a), 1)
        self.assertEqual(note(home_b), 1)
        self.assertEqual(note(home_a), 1)
        self.assertEqual(note(home_b), 1)
        self.assertEqual(ag.current_auth_epoch(), 2)
        self.assertEqual((ag.current_auth_epoch(home_a), ag.current_auth_epoch(home_b)), (1, 1))

    def test_quota_bump_for_one_home_leaves_other_home_token_and_digest_unchanged(self) -> None:
        home_a, home_b = (Path(self._tmp.name) / n for n in ("qa", "qb"))
        for h in (home_a, home_b):
            self.put(ag.AUTH_RELPATHS[0], b"same", home=str(h))
        tok_b, dig_b = ag.auth_generation_token(home_b), compute_env_digest("plan", True, str(home_b))
        tok_a, dig_a = ag.auth_generation_token(home_a), compute_env_digest("plan", True, str(home_a))
        self.assertEqual(ag.note_turn_outcome(_QUOTA_ERR, home=home_a), 1)
        self.assertNotEqual(ag.auth_generation_token(home_a), tok_a)
        self.assertNotEqual(compute_env_digest("plan", True, str(home_a)), dig_a)
        self.assertEqual(ag.auth_generation_token(home_b), tok_b)
        self.assertEqual(compute_env_digest("plan", True, str(home_b)), dig_b)
        self.assertEqual(ag.current_auth_epoch(home_b), 0)

    def test_equivalent_home_paths_share_epoch(self) -> None:
        alias = os.path.join(self.home, "sub", "..")
        self.assertEqual(ag.note_turn_outcome(_QUOTA_ERR, home=alias), 1)
        self.assertEqual(ag.current_auth_epoch(self.home), 1)

    def test_changed_fingerprint_bumps_immediately(self) -> None:
        self.assertEqual(self.note(), 1)
        self.put(ag.AUTH_RELPATHS[0], b"rotated-longer")
        self.assertEqual(self.note(), 2)
        self.assertEqual(self.note(), 2)

    def test_after_cooldown_rebumps(self) -> None:
        self.assertEqual(self.note(), 1)
        self.clock[0] += 59.9
        self.assertEqual(self.note(), 1)
        self.clock[0] += 0.2
        self.assertEqual(self.note(), 2)

    def test_zero_cooldown_always_bumps(self) -> None:
        with mock.patch.dict(os.environ, {_COOLDOWN_ENV: "0"}):
            self.assertEqual([self.note() for _ in range(3)], [1, 2, 3])

    def test_invalid_cooldown_falls_back_or_clamps(self) -> None:
        for raw in ("nan", "inf", "true", "abc", "-5"):
            with (
                self.subTest(raw=raw),
                mock.patch.dict(os.environ, {_COOLDOWN_ENV: raw}),
            ):
                ag.reset_auth_generation_state()
                self.clock[0] += 10_000.0
                first = self.note()
                self.clock[0] += 10.0
                # nan/inf/true/abc -> default 60 (dedup); -5 -> clamp 0 (bump)
                expected = first + 1 if raw == "-5" else first
                self.assertEqual(self.note(), expected)
        with mock.patch.dict(os.environ, {_COOLDOWN_ENV: "99999"}):
            ag.reset_auth_generation_state()
            first = self.note()
            self.clock[0] += 3599.0
            self.assertEqual(self.note(), first)
            self.clock[0] += 2.0
            self.assertEqual(self.note(), first + 1)

    def test_bump_changes_token_for_same_files(self) -> None:
        before = ag.auth_generation_token(self.home)
        self.note()
        after = ag.auth_generation_token(self.home)
        self.assertRegex(after, _HEX16)
        self.assertNotEqual(before, after)

    def test_records_are_lru_bounded(self) -> None:
        tracker = ag._AuthEpochTracker()
        with mock.patch.dict(os.environ, {_COOLDOWN_ENV: "3600"}):
            for i in range(300):
                self.put(ag.AUTH_RELPATHS[1], b"y" * (i + 1))
                tracker.bump(self.home, "lru")
        self.assertEqual(tracker.epoch(), 300)
        self.assertLessEqual(len(tracker._records), 256)


class TestRotationInvalidatesKeys(_Base):
    def _keys(self, digest: str) -> tuple[StandbyProfileKey, SlotAffinityKey]:
        standby = StandbyProfileKey("m", "high", "/w", digest, "zero-canon", "ad")
        affinity = SlotAffinityKey(
            "o", "chat", "agy", "m", "high", "/w", env_digest=digest
        )
        return standby, affinity

    def test_source_rotation_changes_digest_and_keys(self) -> None:
        src, clean = Path(self._tmp.name) / "real", Path(self._tmp.name) / "clean"
        rel_cli = ".gemini/antigravity-cli/antigravity-oauth-token"
        self.put(rel_cli, b"token-v1", home=str(src))
        pairs = agy_gemini_files(
            src / ".gemini",
            src / ".gemini" / "antigravity-cli",
            clean / ".gemini",
            clean / ".gemini" / "antigravity-cli",
        )
        sigs: dict[str, tuple[int, int]] = {}

        def _copy(a: Path, b: Path) -> None:
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(a, b)

        def _sync() -> int:
            return sync_agy_gemini_files(
                pairs, sigs, _copy, None, lambda _p: None, lambda _m: None
            )

        self.assertEqual(_sync(), 1)
        d1 = compute_env_digest("plan", True, str(clean))
        self.assertEqual(compute_env_digest("plan", True, str(clean)), d1)
        k1 = self._keys(d1)
        self.assertEqual(self._keys(d1), k1)
        self.put(rel_cli, b"token-v2-rotated", home=str(src))
        self.assertEqual(_sync(), 1)
        d2 = compute_env_digest("plan", True, str(clean))
        self.assertNotEqual(d1, d2)
        k2 = self._keys(d2)
        self.assertNotEqual(k1[0], k2[0])
        self.assertNotEqual(k1[1], k2[1])


if __name__ == "__main__":
    unittest.main()
