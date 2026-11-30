from __future__ import annotations

import itertools
import unittest

from core import wave2_flags as flags


class FlagResolutionTests(unittest.TestCase):
    def test_default_warn_canary_and_garbage_matrix(self) -> None:
        for flag in flags.WAVE2_MODE_FLAGS:
            with self.subTest(flag=flag, value="default"):
                self.assertEqual(flags.resolved_mode(flag, {}), "off")
            with self.subTest(flag=flag, value="warn"):
                self.assertEqual(flags.resolved_mode(flag, {flag: "warn"}), "shadow")
            for garbage in ("garbage", "yes", "2", "ENFORCEE", ""):
                with self.subTest(flag=flag, value=garbage):
                    self.assertEqual(flags.resolved_mode(flag, {flag: garbage}), "off")

            env = {flag: "canary"}
            if flag == flags.FLAG_SPI_V2_MODE:
                env[flags.FLAG_ERROR_CODE_V2] = "enforce"
                expected = "canary"
            else:
                expected = "off"
            with self.subTest(flag=flag, value="canary"):
                self.assertEqual(flags.resolved_mode(flag, env), expected)

    def test_rule_1_spi_error_code_all_twelve_combinations(self) -> None:
        spi_modes = ("off", "shadow", "canary", "enforce")
        error_modes = ("off", "shadow", "enforce")
        for spi_mode, error_mode in itertools.product(spi_modes, error_modes):
            with self.subTest(spi=spi_mode, error_code=error_mode):
                env = {
                    flags.FLAG_SPI_V2_MODE: spi_mode,
                    flags.FLAG_ERROR_CODE_V2: error_mode,
                }
                expected = spi_mode
                if spi_mode in {"canary", "enforce"} and error_mode != "enforce":
                    expected = "shadow"
                self.assertEqual(flags.resolved_mode(flags.FLAG_SPI_V2_MODE, env), expected)

    def test_rule_3_receipt_contract_full_three_by_two_by_two_table(self) -> None:
        receipt_modes = ("off", "shadow", "enforce")
        for receipt, contract_shadow, contract_enforce in itertools.product(
            receipt_modes, (False, True), (False, True)
        ):
            label = f"receipt={receipt},shadow={contract_shadow},enforce={contract_enforce}"
            with self.subTest(label):
                env = {
                    flags.FLAG_RECEIPT_ENFORCE_MODE: receipt,
                    flags.FLAG_CONTRACT_SHADOW: "1" if contract_shadow else "0",
                    flags.FLAG_CONTRACT_ENFORCE: "1" if contract_enforce else "0",
                }
                resolved = flags.resolved_mode(flags.FLAG_RECEIPT_ENFORCE_MODE, env)
                self.assertEqual(resolved, receipt)
                self.assertEqual(
                    flags.shadow_active(flags.FLAG_RECEIPT_ENFORCE_MODE, env),
                    receipt in ("shadow", "enforce"),
                )
                self.assertEqual(
                    flags.observation_active(flags.FLAG_RECEIPT_ENFORCE_MODE, env),
                    receipt != "off" and (contract_shadow or contract_enforce),
                )
                disabled_expected = (
                    receipt != "off" and not contract_shadow and not contract_enforce
                )
                report = flags.report(env)
                self.assertEqual(
                    "receipt_shadow_export_disabled" in report["degraded"],
                    disabled_expected,
                )

    def test_receipt_shadow_never_collapses_and_enforce_is_sticky(self) -> None:
        for shadow_flag in ("0", "1"):
            for enforce_flag in ("0", "1"):
                base = {
                    flags.FLAG_CONTRACT_SHADOW: shadow_flag,
                    flags.FLAG_CONTRACT_ENFORCE: enforce_flag,
                }
                shadow_env = base | {flags.FLAG_RECEIPT_ENFORCE_MODE: "shadow"}
                enforce_env = base | {flags.FLAG_RECEIPT_ENFORCE_MODE: "enforce"}
                self.assertEqual(
                    flags.resolved_mode(flags.FLAG_RECEIPT_ENFORCE_MODE, shadow_env),
                    "shadow",
                )
                self.assertEqual(
                    flags.resolved_mode(flags.FLAG_RECEIPT_ENFORCE_MODE, enforce_env),
                    "enforce",
                )

    def test_grace_defaults_truthy_values_and_flag_independence(self) -> None:
        grace_flags = (
            flags.FLAG_SSE_DIGEST_LEGACY_GRACE,
            flags.FLAG_MUSE_OWNER_LEGACY_GRACE,
        )
        for flag in grace_flags:
            with self.subTest(flag=flag, value="default"):
                self.assertFalse(flags.grace_enabled(flag, {}))
            for value in ("1", "true"):
                with self.subTest(flag=flag, value=value):
                    self.assertTrue(flags.grace_enabled(flag, {flag: value}))
                    for other in grace_flags:
                        if other != flag:
                            self.assertFalse(flags.grace_enabled(other, {flag: value}))
            with self.subTest(flag=flag, value="garbage"):
                self.assertFalse(flags.grace_enabled(flag, {flag: "garbage"}))

    def test_report_not_degraded_when_prerequisites_satisfied(self) -> None:
        rep_ok = flags.report({flags.FLAG_SPI_V2_MODE: "enforce", flags.FLAG_ERROR_CODE_V2: "enforce"})
        self.assertEqual(rep_ok["degraded"], [])
        rep_shadow = flags.report({flags.FLAG_SPI_V2_MODE: "shadow", flags.FLAG_ERROR_CODE_V2: "off"})
        self.assertEqual(rep_shadow["degraded"], [])


if __name__ == "__main__":
    unittest.main()
