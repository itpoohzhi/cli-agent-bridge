"""Zero-I/O unit tests for native Codex instructions and thread policy identity."""

from __future__ import annotations

import hashlib
import json
import unittest
from collections import UserDict
from collections.abc import Mapping
from typing import cast

from core.stdio_resident import codex_commentary_policy as ccp
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import codex_system_policy as csp
from core.stdio_resident import gateway_policy


def _fp(
    base: str | None = "база",
    dev: str | None = "dev",
    suppress: bool = True,
    zero: bool = False,
    native: bool = True,
) -> str:
    return csp.compute_codex_policy_fp(
        base_instructions=base,
        developer_instructions=dev,
        suppress_tools=suppress,
        zero_canon=zero,
        native_enabled=native,
    )


class NativeFlagTests(unittest.TestCase):
    def test_dynamic_config_overrides_env_and_default(self) -> None:
        key = csp.NATIVE_SYSTEM_INSTRUCTIONS_ENV
        self.assertEqual(key, "BRIDGE_CODEX_NATIVE_SYSTEM_INSTRUCTIONS_ENABLED")
        self.assertFalse(csp.read_native_system_flag({}, dynamic_config_reader=lambda: {}))
        self.assertTrue(csp.read_native_system_flag({key: "1"}, dynamic_config_reader=lambda: {}))
        self.assertFalse(csp.read_native_system_flag({key: "0"}, dynamic_config_reader=lambda: {}))
        self.assertFalse(csp.read_native_system_flag({key: "1"}, dynamic_config_reader=lambda: {key: False}))
        self.assertTrue(csp.read_native_system_flag({key: "0"}, dynamic_config_reader=lambda: {key: True}))

    def test_snapshot_error_fails_closed(self) -> None:
        error = gateway_policy.ConfigSnapshotError("snapshot unavailable")

        def broken_snapshot() -> None:
            raise error

        env = {csp.NATIVE_SYSTEM_INSTRUCTIONS_ENV: "1"}
        self.assertFalse(csp.read_native_system_flag(env, dynamic_config_reader=broken_snapshot))

    def test_malformed_json_fails_closed(self) -> None:
        def broken_json() -> None:
            json.loads('{"broken":')

        env = {csp.NATIVE_SYSTEM_INSTRUCTIONS_ENV: "1"}
        self.assertFalse(csp.read_native_system_flag(env, dynamic_config_reader=broken_json))


class CallerSystemTests(unittest.TestCase):
    def test_extract_leading_roles_and_stop_at_user(self) -> None:
        messages = (
            None,
            UserDict({"role": "system", "content": "first"}),
            {"role": "developer", "content": "second"},
            {"role": "user", "content": "question"},
            {"role": "system", "content": "late"},
        )
        result = csp.extract_codex_caller_system(messages)
        self.assertIn("first", result)
        self.assertIn("second", result)
        self.assertLess(result.index("first"), result.index("second"))
        self.assertNotIn("question", result)
        self.assertNotIn("late", result)

    def test_extract_invalid_or_nonleading(self) -> None:
        for messages in (None, "str", [], (), [None, 42], [{"role": "user", "content": "hello"}]):
            with self.subTest(messages=messages):
                self.assertEqual(csp.extract_codex_caller_system(messages), "")

    def test_compose_preserves_legacy_bytes(self) -> None:
        base, dev = " base\r\n", " dev \n"
        for enabled, caller in ((False, " caller "), (True, " \r\n")):
            with self.subTest(enabled=enabled):
                result = csp.compose_codex_instructions(
                    base_suppression=base, dev_suppression=dev, caller_system=caller, native_enabled=enabled,
                )
                self.assertEqual(result, (base, dev))

    def test_compose_native_appends_only_to_developer(self) -> None:
        result = csp.compose_codex_instructions(
            base_suppression="base", dev_suppression="dev", caller_system="  caller\ntext  ", native_enabled=True,
        )
        self.assertEqual(result, ("base", "dev\n\ncaller\ntext"))

    def test_strip_exact_block_and_preserve_original_remainder(self) -> None:
        strip = csp.strip_leading_system_block
        self.assertEqual(strip("[system]\nPolicy\n\n[user]\nHello", " Policy "), "[user]\nHello")
        malformed = "[system]\nPolicy\n[tool\nresult x]\nHello"
        self.assertEqual(strip(malformed, caller_system="Policy"), malformed)
        self.assertEqual(strip("[system]\nPolicy\n[user]\nHello", "Policy"), "[user]\nHello")
        prompt = "[system]\r\nfirst\r\nsecond\r\n\r\n[user]\r\nhello\r\n"
        self.assertEqual(strip(prompt, "first\nsecond"), "[user]\r\nhello\r\n")
        self.assertEqual(strip(prompt, "first\r\nsecond"), "[user]\r\nhello\r\n")
        proto = "[system]\n# Tool calling protocol\nKeep this directive."
        self.assertEqual(strip(f"[system]\nPolicy\n\n{proto}\n\n[user]\nHello", "Policy"), f"{proto}\n\n[user]\nHello")

    def test_strip_protects_boundary_mismatch_and_empty_remainder(self) -> None:
        for prompt, caller in (
            ("", "caller"),
            ("[system]\ncaller\n\n[user]\nhello", " "),
            ("[system]\r\nother\r\n\r\n[user]\r\nhello", "caller"),
            ("[system]\ncaller-extra\n\n[user]\nhello", "caller"),
            ("[system]\ncaller\ncontinued\n\n[user]\nhello", "caller"),
            ("[system]\nPolicy\n\nMore policy\n\n[user]\nHello", "Policy"),
            ("[system]\nPolicy\n[arbitrary]\nHello", "Policy"),
            ("prefix\n[system]\ncaller\n\n[user]\nhello", "caller"),
            ("[system]\ncaller", "caller"),
            ("[system]\ncaller\n\n", "caller"),
            ("[system]\ncaller\n\n  \r\n", "caller"),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(csp.strip_leading_system_block(prompt, caller), prompt)

    def test_strip_never_removes_tool_protocol(self) -> None:
        protocol = "[system]\n# Tool calling protocol\nKeep this directive."
        prompt = f"[system]\ncaller\n\n{protocol}\n\n[user]\nhello"
        self.assertEqual(csp.strip_leading_system_block(prompt, "caller"), f"{protocol}\n\n[user]\nhello")
        self.assertEqual(csp.strip_leading_system_block(prompt, f"caller\n\n{protocol}"), prompt)
        bare = "[system]\ncaller\n\n# Tool calling protocol\nKeep.\n\n[user]\nhello"
        self.assertEqual(csp.strip_leading_system_block(bare, "caller"), bare)
        prefixed = f"{protocol}\n\n[system]\ncaller\n\n[user]\nhello"
        self.assertEqual(csp.strip_leading_system_block(prefixed, "caller"), prefixed)


class PolicyFingerprintTests(unittest.TestCase):
    def test_deterministic_canonical_digest_and_all_fields(self) -> None:
        canonical = (
            '{"base_instructions":"база","developer_instructions":"dev","native_enabled":true,'
            '"suppress_tools":true,"v":1,"zero_canon":false}'
        )
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.assertEqual(_fp(), expected)
        self.assertEqual(_fp(), _fp())
        self.assertEqual(_fp(None, None), _fp("", ""))
        variants = (_fp(base="other"), _fp(dev="other"), _fp(suppress=False), _fp(zero=True), _fp(native=False))
        self.assertEqual(len({expected, *variants}), 6)

    def test_restart_for_policy_drift(self) -> None:
        for current, desired, suppress, explicit, expected in (
            ("same", "same", True, False, False),
            ("old", "new", True, False, True),
            ("old", "", True, False, True),
            ("", "new", True, False, False),
            ("", "", True, False, False),
            ("", "new", False, False, True),
            ("same", "same", True, True, True),
        ):
            with self.subTest(current=current, desired=desired, suppress=suppress, explicit=explicit):
                result = csp.should_restart_for_policy_drift(
                    state_policy_fp=current, desired_policy_fp=desired, state_suppress=True,
                    desired_suppress=suppress, explicit_new_thread=explicit,
                )
                self.assertEqual(result, expected)


class ProtocolPolicyTests(unittest.TestCase):
    def _start(
        self, dev: str, native: bool, suppress: bool = True, zero: bool = False,
        enforce: bool | None = None,
    ) -> fsm.ProtocolState:
        initial = fsm.ProtocolState(phase=fsm.ProtocolPhase.INITIALIZED)
        payload: dict[str, object] = {
            "base_instructions": "база", "developer_instructions": dev,
            "suppress_tools": suppress, "zero_canon": zero, "native_system_enabled": native,
        }
        if enforce is not None:
            payload["developer_instructions_enforce"] = enforce
        state, effects = fsm.transition(initial, fsm.ProtocolEvent(fsm.EventKind.START_THREAD, payload))
        self.assertEqual(state.phase, fsm.ProtocolPhase.THREAD_STARTING)
        self.assertEqual(effects[0].payload["method"], "thread/start")
        params = cast(Mapping[str, object], effects[0].payload["params"])
        self.assertNotIn("native_system_enabled", params)
        self.assertNotIn("developer_instructions_enforce", params)
        self.assertNotIn("policy_fp", params)
        if suppress or zero:
            self.assertEqual(params["baseInstructions"], "база")
            self.assertEqual(params["developerInstructions"], dev)
        else:
            self.assertNotIn("baseInstructions", params)
            self.assertNotIn("developerInstructions", params)
        return state

    def test_start_thread_fingerprints_and_preserves_enforcement(self) -> None:
        directive = ccp.COMMENTARY_NO_STOP_DIRECTIVE
        first = self._start(directive, True)
        changed_dev = self._start(directive + "\ncaller", True)
        changed_native = self._start(directive, False)
        self.assertEqual(first.policy_fp, _fp(dev=directive))
        self.assertNotEqual(first.policy_fp, changed_dev.policy_fp)
        self.assertNotEqual(first.policy_fp, changed_native.policy_fp)
        self.assertTrue(first.developer_instructions_enforce)
        self.assertTrue(changed_dev.developer_instructions_enforce)
        self.assertTrue(changed_native.developer_instructions_enforce)
        self.assertFalse(self._start("dev", True).developer_instructions_enforce)

    def test_explicit_enforce_false_overrides_directive_in_caller_text(self) -> None:
        dev = f"gateway\n\n{ccp.COMMENTARY_NO_STOP_DIRECTIVE}"
        self.assertFalse(self._start(dev, True, enforce=False).developer_instructions_enforce)
        self.assertTrue(self._start("gateway", True, enforce=True).developer_instructions_enforce)
        self.assertFalse(self._start(dev, True, suppress=False, enforce=True).developer_instructions_enforce)

    def test_instruction_gate_and_legacy_default(self) -> None:
        self.assertEqual(fsm.ProtocolState().policy_fp, "")
        blocked = self._start(ccp.COMMENTARY_NO_STOP_DIRECTIVE, True, suppress=False)
        self.assertEqual(blocked.policy_fp, "")
        self.assertFalse(blocked.developer_instructions_enforce)
        zero = self._start("dev", True, suppress=False, zero=True)
        self.assertEqual(zero.policy_fp, _fp(suppress=False, zero=True))
