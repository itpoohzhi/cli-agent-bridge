from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import io
import json
import unittest
from contextlib import redirect_stderr

from core.wave2_flags import FLAG_MUSE_OWNER_LEGACY_GRACE, FLAG_MUSE_OWNER_POLICY_V2
from core.turn_owner_shadow import (
    OWNER_FMT_V2,
    OWNER_HASH_ALG_V2,
    OWNER_SALT_ENV,
    check,
    compute_owner_hmac_v2,
    get_metrics,
    is_rb6_grace_ready,
    legacy_owner_sha256,
    validate_owner_secret_preimage,
)

TOKEN = "my-secret-token-1234"
SALT_TEXT = "test-salt-value"
SALT = b"test-salt-value"


def _env(mode: str = "enforce", *, salt: bool = True, grace: str = "0") -> dict[str, str]:
    env = {FLAG_MUSE_OWNER_POLICY_V2: mode, FLAG_MUSE_OWNER_LEGACY_GRACE: grace}
    if salt:
        env[OWNER_SALT_ENV] = SALT_TEXT
    return env


def _legacy_store(token: str = TOKEN) -> dict[str, object]:
    return {"owner_hash": legacy_owner_sha256(token)}


def _v2_store(token: str = TOKEN) -> dict[str, object]:
    return {
        "owner_hash": legacy_owner_sha256(token),
        "owner_hash_v2": compute_owner_hmac_v2(token, SALT),
        "owner_hash_alg": OWNER_HASH_ALG_V2,
        "owner_fmt": OWNER_FMT_V2,
    }


def _stored_sha256(stored: dict[str, object]) -> str:
    wire = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(wire).hexdigest()


class OwnerB12Tests(unittest.TestCase):
    def setUp(self) -> None:
        get_metrics().reset()

    def tearDown(self) -> None:
        get_metrics().reset()

    def test_f023_golden_vector_and_secret_validation(self) -> None:
        expected = base64.urlsafe_b64encode(
            hmac.new(b"test-salt-value", b"my-secret-token-1234", hashlib.sha256).digest()
        ).decode("ascii").rstrip("=")
        actual = compute_owner_hmac_v2(TOKEN, SALT)
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 43)
        with self.assertRaisesRegex(ValueError, "owner salt required"):
            compute_owner_hmac_v2(TOKEN, b"")
        self.assertEqual(legacy_owner_sha256(TOKEN), hashlib.sha256(TOKEN.encode()).hexdigest())
        self.assertIsNone(validate_owner_secret_preimage("x" * 15))
        self.assertEqual(validate_owner_secret_preimage("x" * 16), "x" * 16)
        self.assertEqual(validate_owner_secret_preimage("x" * 128), "x" * 128)
        self.assertIsNone(validate_owner_secret_preimage("x" * 129))
        self.assertIsNone(validate_owner_secret_preimage(b"x" * 16))

    def test_off_needs_no_salt_and_has_no_side_effects(self) -> None:
        stored = _legacy_store()
        before = copy.deepcopy(stored)
        decision = check("RUNNING_DETACHED", stored, TOKEN, env=_env("off", salt=False))
        self.assertEqual((decision.allowed, decision.http_status), (True, 200))
        self.assertEqual(stored, before)
        self.assertTrue(all(value == 0 for value in get_metrics().snapshot().values()))

    def test_shadow_is_observe_only_and_legacy_authoritative(self) -> None:
        stored = _v2_store("another-valid-token")
        stored["owner_hash"] = legacy_owner_sha256(TOKEN)
        before = copy.deepcopy(stored)
        digest = _stored_sha256(stored)
        decision = check(
            "RUNNING_DETACHED", stored, TOKEN, intent="read_only", env=_env("shadow")
        )
        self.assertEqual((decision.allowed, decision.http_status), (True, 200))
        self.assertEqual(stored, before)
        self.assertEqual(_stored_sha256(stored), digest)
        self.assertEqual(get_metrics().shadow_divergence_total, 1)

    def test_shadow_missing_salt_warns_without_409_exit_or_mutation(self) -> None:
        stored = _legacy_store()
        before = copy.deepcopy(stored)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            decision = check(
                "RUNNING_ATTACHED", stored, TOKEN, intent="read_only", env=_env("shadow", salt=False)
            )
        self.assertEqual((decision.allowed, decision.http_status), (True, 200))
        self.assertNotEqual(decision.http_status, 409)
        self.assertEqual(stored, before)
        self.assertIn("owner_policy_warning", stderr.getvalue())
        self.assertNotIn(TOKEN, stderr.getvalue())
        self.assertEqual(get_metrics().owner_salt_unavailable_total, 1)

    def test_enforce_without_salt_exits_78(self) -> None:
        for salt_env in (
            {FLAG_MUSE_OWNER_POLICY_V2: "enforce"},
            {FLAG_MUSE_OWNER_POLICY_V2: "enforce", OWNER_SALT_ENV: ""},
        ):
            with self.subTest(salt_env=salt_env):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    check("RUNNING_DETACHED", _v2_store(), TOKEN, env=salt_env)
                self.assertEqual(raised.exception.code, 78)
                self.assertEqual(
                    stderr.getvalue(),
                    "owner_policy_error: BRIDGE_TURN_OWNER_SALT is required in enforce mode\n",
                )

    def test_enforce_v2_hash_and_state_matrix(self) -> None:
        cases = (
            ("RUNNING_ATTACHED", True, 200, ""),
            ("RUNNING_DETACHED", True, 200, ""),
            ("RUNNING_ATTACHED", False, 409, "turn_in_flight"),
            ("RUNNING_DETACHED", False, 403, "owner_mismatch"),
        )
        for state, valid, status, code in cases:
            with self.subTest(state=state, valid=valid):
                stored = _v2_store(TOKEN if valid else "another-valid-token")
                before = copy.deepcopy(stored)
                decision = check(state, stored, TOKEN, env=_env("enforce"))
                self.assertEqual(decision.http_status, status)
                self.assertEqual(decision.error_code, code)
                self.assertEqual(decision.allowed, status == 200)
                self.assertEqual(stored, before)

    def test_unsalted_takeover_is_forbidden_even_with_grace(self) -> None:
        cases = (
            ("RUNNING_ATTACHED", "read_only", 409, "turn_in_flight"),
            ("RUNNING_DETACHED", "attach", 403, "owner_mismatch"),
        )
        for state, intent, status, code in cases:
            with self.subTest(state=state, intent=intent):
                stored = _legacy_store()
                before = copy.deepcopy(stored)
                decision = check(
                    state, stored, TOKEN, intent=intent, env=_env("enforce", grace="1")
                )
                self.assertEqual((decision.http_status, decision.error_code), (status, code))
                self.assertEqual(decision.reason, "unsalted_takeover_forbidden")
                self.assertEqual(stored, before)
        self.assertEqual(get_metrics().owner_unsalted_accept_total, 0)

    def test_grace_upgrade_preserves_legacy_hash_and_rolls_back(self) -> None:
        stored = _legacy_store()
        legacy_hash = stored["owner_hash"]
        decision = check(
            "RUNNING_DETACHED", stored, TOKEN, intent="read_only", env=_env("enforce", grace="1")
        )
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.read_only)
        self.assertTrue(decision.upgraded)
        self.assertEqual(stored["owner_hash"], legacy_hash)
        self.assertEqual(stored["owner_hash_v2"], compute_owner_hmac_v2(TOKEN, SALT))
        self.assertEqual(stored["owner_hash_alg"], OWNER_HASH_ALG_V2)
        self.assertEqual(stored["owner_fmt"], OWNER_FMT_V2)
        self.assertEqual(get_metrics().owner_unsalted_accept_total, 1)
        rollback = check("RUNNING_DETACHED", stored, TOKEN, env=_env("off", salt=False))
        self.assertEqual((rollback.allowed, rollback.http_status), (True, 200))

    def test_grace_wrong_legacy_hash_does_not_upgrade(self) -> None:
        stored = _legacy_store("another-valid-token")
        before = copy.deepcopy(stored)
        decision = check(
            "RUNNING_DETACHED", stored, TOKEN, intent="read_only", env=_env("enforce", grace="1")
        )
        self.assertEqual((decision.http_status, decision.error_code), (403, "owner_mismatch"))
        self.assertEqual(stored, before)
        self.assertEqual(get_metrics().owner_unsalted_accept_total, 0)

    def test_no_grace_premigration_is_unverifiable(self) -> None:
        stored = _legacy_store()
        decision = check(
            "RUNNING_DETACHED", stored, TOKEN, intent="read_only", env=_env("enforce")
        )
        self.assertEqual(decision.http_status, 403)
        self.assertEqual(decision.reason, "owner_migration_unverifiable")
        self.assertEqual(get_metrics().owner_migration_unverifiable_total, 1)

    def test_v2_format_without_algorithm_is_marker_lost(self) -> None:
        stored = _legacy_store()
        stored["owner_fmt"] = OWNER_FMT_V2
        decision = check(
            "RUNNING_DETACHED", stored, TOKEN, intent="read_only", env=_env("enforce", grace="1")
        )
        self.assertEqual((decision.http_status, decision.error_code), (403, "owner_marker_lost"))
        self.assertEqual(decision.reason, "owner_marker_lost")
        self.assertEqual(get_metrics().owner_marker_lost_total, 1)

    def test_rb6_grace_boundaries(self) -> None:
        self.assertFalse(is_rb6_grace_ready(0, 999, 86400.0, 60.0))
        self.assertTrue(is_rb6_grace_ready(0, 1000, 86400.0, 60.0))
        self.assertFalse(is_rb6_grace_ready(0, 1000, 86399.0, 60.0))
        self.assertFalse(is_rb6_grace_ready(1, 1000, 86400.0, 60.0))
        self.assertFalse(is_rb6_grace_ready(0, 1000, 86400.0, 90000.0))
        self.assertTrue(is_rb6_grace_ready(0, 1000, 90000.0, 90000.0))

    def test_unknown_metric_empty_off_and_bad_v2_type(self) -> None:
        with self.assertRaises(KeyError):
            get_metrics().bump("unknown_metric")
        d_off = check("RUNNING_DETACHED", {}, TOKEN, env=_env("off", salt=False))
        self.assertEqual((d_off.allowed, d_off.http_status), (False, 403))
        bad_v2: dict[str, object] = {"owner_hash_alg": OWNER_HASH_ALG_V2, "owner_hash_v2": 123}
        d_bad = check("RUNNING_DETACHED", bad_v2, TOKEN, intent="read_only", env=_env("enforce"))
        self.assertEqual((d_bad.allowed, d_bad.http_status), (False, 403))
        non_ascii: dict[str, object] = {"owner_hash_alg": OWNER_HASH_ALG_V2, "owner_hash_v2": "кириллица"}
        d_na = check("RUNNING_DETACHED", non_ascii, TOKEN, intent="read_only", env=_env("enforce"))
        self.assertEqual((d_na.allowed, d_na.http_status), (False, 403))


if __name__ == "__main__":
    unittest.main()
