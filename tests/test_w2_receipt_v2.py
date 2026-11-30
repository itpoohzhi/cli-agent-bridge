from __future__ import annotations

import unittest
from unittest.mock import patch

from core.receipt_v2 import (
    FLAG_RECEIPT_ENFORCE_MODE,
    ReceiptV2,
    VerifyResult,
    digest_of,
    from_agy_loss_receipt,
    from_x_bridge_loss,
    get_metrics,
    observe,
    seal,
    verify_receipt,
)


class ReceiptV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        get_metrics().reset()

    def test_seal_and_verify_ok(self) -> None:
        envelope = {"schema": "x_bridge_loss/v2", "loss": ["δ", 2]}
        receipt = seal(envelope, source="test")
        self.assertIsInstance(receipt, ReceiptV2)
        self.assertEqual(receipt.envelope, envelope)
        self.assertEqual(receipt.digest, digest_of(envelope))
        self.assertEqual(verify_receipt(receipt), VerifyResult.OK)
        self.assertEqual(
            verify_receipt(
                {
                    "schema": "receipt/v2",
                    "envelope": dict(envelope),
                    "digest": receipt.digest,
                }
            ),
            VerifyResult.OK,
        )

    def test_verify_invalid_and_unverifiable_legacy(self) -> None:
        receipt = seal({"value": 1})
        tampered = ReceiptV2({"value": 2}, receipt.digest)
        self.assertEqual(verify_receipt(tampered), VerifyResult.INVALID)
        self.assertEqual(verify_receipt(None), VerifyResult.UNVERIFIABLE_LEGACY)
        self.assertEqual(
            verify_receipt({"schema": "x_bridge_loss/v2"}),
            VerifyResult.UNVERIFIABLE_LEGACY,
        )
        salted = {
            "schema": "x_bridge_loss/v2",
            "digest": "legacy",
            "digest_mode": "salted_hmac",
            "prompt_digest": "0123456789abcdef",
        }
        self.assertEqual(verify_receipt(salted), VerifyResult.UNVERIFIABLE_LEGACY)
        self.assertEqual(
            verify_receipt({"schema": "receipt/v2", "digest": 4}),
            VerifyResult.INVALID,
        )

    def test_normalizers(self) -> None:
        wire = {"schema": "x_bridge_loss/v2", "usage": {"input": 3}}
        first = from_x_bridge_loss(wire)
        second = from_agy_loss_receipt({"kind": "agy", "lost": True})
        self.assertEqual(first.source, "x_bridge_loss/v2")
        self.assertEqual(second.source, "agy_loss_receipt")
        self.assertEqual(verify_receipt(first), VerifyResult.OK)
        self.assertEqual(verify_receipt(second), VerifyResult.OK)

    def test_off_disables_all_observation(self) -> None:
        result = observe({"schema": "x_bridge_loss/v2"}, "x_bridge_loss", "off")
        self.assertIsNone(result)
        self.assertEqual(get_metrics().snapshot()["normalized_total"], 0)

    def test_shadow_always_runs_locally_when_export_disabled(self) -> None:
        with patch("core.receipt_v2.observation_active", return_value=False):
            result = observe(
                {"schema": "x_bridge_loss/v2", "n": 1},
                "x_bridge_loss",
                "shadow",
            )
        metrics = get_metrics().snapshot()
        self.assertEqual(result, VerifyResult.OK)
        self.assertEqual(metrics["normalized_total"], 1)
        self.assertEqual(metrics["verified_total"], 1)
        self.assertEqual(metrics["exported_total"], 0)
        self.assertEqual(metrics["export_disabled_total"], 1)

    def test_enforce_runs_locally_and_exports_when_active(self) -> None:
        with patch("core.receipt_v2.observation_active", return_value=True):
            result = observe({"kind": "agy", "n": 2}, "agy", "enforce")
        metrics = get_metrics().snapshot()
        self.assertEqual(result, VerifyResult.OK)
        self.assertEqual(metrics["normalized_total"], 1)
        self.assertEqual(metrics["verified_total"], 1)
        self.assertEqual(metrics["exported_total"], 1)
        self.assertEqual(metrics["export_disabled_total"], 0)

    def test_observe_none_is_legacy_not_quarantine(self) -> None:
        result = observe(None, "x_bridge_loss", "enforce")
        self.assertEqual(result, VerifyResult.UNVERIFIABLE_LEGACY)
        metrics = get_metrics().snapshot()
        self.assertEqual(metrics["unverifiable_legacy_total"], 1)
        self.assertEqual(metrics["invalid_total"], 0)
        self.assertEqual(metrics["normalized_total"], 0)

    def test_mode_is_resolved_from_single_flag(self) -> None:
        with patch.dict("os.environ", {FLAG_RECEIPT_ENFORCE_MODE: "off"}):
            self.assertIsNone(observe({}, "agy"))
        with patch.dict("os.environ", {FLAG_RECEIPT_ENFORCE_MODE: "shadow"}):
            with patch("core.receipt_v2.observation_active", return_value=False):
                self.assertEqual(observe({}, "agy"), VerifyResult.OK)

    def test_salted_hmac_requires_hex16_prompt_digest(self) -> None:
        for pd in ("not-hex-16", "z" * 16):
            bad = {
                "schema": "x_bridge_loss/v2",
                "digest_mode": "salted_hmac",
                "prompt_digest": pd,
                "digest": "tampered",
            }
            self.assertEqual(verify_receipt(bad), VerifyResult.INVALID)
        self.assertEqual(verify_receipt({"schema": "receipt/v2", "envelope": {}, "digest": 123}), VerifyResult.INVALID)
        self.assertEqual(verify_receipt({"schema": "receipt/v2", "envelope": {"a": 1}, "digest": "dïgest"}), VerifyResult.INVALID)
        for unhashable in (["bad"], {"a": 1}, 42):
            self.assertEqual(verify_receipt({"schema": unhashable}), VerifyResult.INVALID)
            self.assertEqual(verify_receipt({"type": unhashable}), VerifyResult.INVALID)
        self.assertEqual(verify_receipt({"schema": None, "type": "agy_loss_receipt"}), VerifyResult.UNVERIFIABLE_LEGACY)
        self.assertEqual(verify_receipt("not-a-mapping"), VerifyResult.INVALID)

    def test_observe_accepts_presealed_and_v2_dict(self) -> None:
        sealed = seal({"a": 1}, source="agy")
        v2_dict = {"schema": "receipt/v2", "envelope": {"a": 1}, "digest": sealed.digest}
        with patch("core.receipt_v2.observation_active", return_value=True):
            self.assertEqual(observe(sealed, "agy", "shadow"), VerifyResult.OK)
            self.assertEqual(observe(v2_dict, "agy", "shadow"), VerifyResult.OK)
            self.assertEqual(observe({"schema": "x_bridge_loss/v2"}, "other", "shadow"), VerifyResult.OK)
        from core.receipt_v2 import _normalize
        self.assertEqual(_normalize({"n": 1}, "x_bridge_loss").source, "x_bridge_loss/v2")
        self.assertEqual(_normalize({"schema": "x_bridge_loss/v2"}, "other").source, "x_bridge_loss/v2")


if __name__ == "__main__":
    unittest.main()
