from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from unittest import TestCase
from unittest.mock import patch

from core.first_progress_policy import (
    FirstProgressSnapshot,
    bind_first_progress_snapshot,
    is_header_feature_enabled,
)
from core.stream_deadline_contract import (
    AdmissionInput,
    DeadlineInputs,
    admit_attempts,
    resolve_deadlines,
)


class TestFirstProgressPolicy(TestCase):
    def assert_protected_fields(
        self,
        snapshot: FirstProgressSnapshot,
        inputs: DeadlineInputs,
    ) -> None:
        baseline = resolve_deadlines(inputs)
        delta_idle = snapshot.baseline_idle_s - baseline.idle_s
        delta_cap = snapshot.baseline_safety_cap_s - baseline.safety_cap_s
        self.assertEqual(delta_idle, 0.0)
        self.assertEqual(delta_cap, 0.0)
        self.assertEqual(snapshot.baseline_first_event_s, baseline.first_event_s)
        self.assertTrue(snapshot.attach_preserves_existing_budget)

    def test_disabled_ignores_header_override(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        baseline = resolve_deadlines(inputs)
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=240.0,
            enabled=False,
            total_budget_s=900.0,
        )
        expected = admit_attempts(
            AdmissionInput(
                total_budget_s=900.0,
                reserve_s=45.0,
                backoff_cap_s=0.0,
                requested_attempts=1,
                first_event_s=baseline.first_event_s,
            )
        )
        self.assertFalse(snapshot.enabled)
        self.assertIsNone(snapshot.header_override_s)
        self.assertEqual(
            snapshot.effective_first_event_s,
            expected.effective_first_event_s,
        )
        self.assertEqual(snapshot.admitted_attempts, expected.admitted_attempts)
        self.assert_protected_fields(snapshot, inputs)

    def test_missing_header_uses_baseline(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        with_header_disabled = bind_first_progress_snapshot(
            inputs,
            header_override_s=None,
            enabled=False,
            total_budget_s=900.0,
        )
        with_header_enabled = bind_first_progress_snapshot(
            inputs,
            header_override_s=None,
            enabled=True,
            total_budget_s=900.0,
        )
        self.assertIsNone(with_header_enabled.header_override_s)
        self.assertEqual(
            with_header_enabled.effective_first_event_s,
            with_header_disabled.effective_first_event_s,
        )
        self.assertEqual(
            with_header_enabled.admitted_attempts,
            with_header_disabled.admitted_attempts,
        )
        self.assert_protected_fields(with_header_enabled, inputs)

    def test_enabled_override_with_sufficient_budget(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=240.0,
            enabled=True,
            total_budget_s=900.0,
        )
        self.assertTrue(snapshot.enabled)
        self.assertEqual(snapshot.header_override_s, 240.0)
        self.assertEqual(snapshot.effective_first_event_s, 240.0)
        self.assertIsNone(snapshot.clamp_reason)
        self.assertEqual(snapshot.policy_revision, "v1")
        self.assert_protected_fields(snapshot, inputs)

    def test_override_is_clamped_by_total_budget_after_reserve(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=240.0,
            enabled=True,
            total_budget_s=240.0,
            reserve_s=45.0,
        )
        self.assertEqual(snapshot.header_override_s, 240.0)
        self.assertEqual(snapshot.effective_first_event_s, 195.0)
        self.assertEqual(snapshot.clamp_reason, "first_event_exceeds_total")
        self.assert_protected_fields(snapshot, inputs)

    def test_override_is_capped_before_admission(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        baseline = resolve_deadlines(inputs)
        override = baseline.safety_cap_s + 240.0
        total_budget = baseline.safety_cap_s * 4.0 + 900.0
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=override,
            enabled=True,
            total_budget_s=total_budget,
        )
        self.assertEqual(snapshot.header_override_s, override)
        self.assertEqual(
            snapshot.effective_first_event_s,
            baseline.safety_cap_s,
        )
        self.assertIsNone(snapshot.clamp_reason)
        self.assert_protected_fields(snapshot, inputs)

    def test_admission_receives_requested_budget_parameters(self) -> None:
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        baseline = resolve_deadlines(inputs)
        first_event = min(240.0, baseline.safety_cap_s)
        expected = admit_attempts(
            AdmissionInput(
                total_budget_s=900.0,
                reserve_s=60.0,
                backoff_cap_s=15.0,
                requested_attempts=3,
                first_event_s=first_event,
            )
        )
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=240.0,
            enabled=True,
            total_budget_s=900.0,
            reserve_s=60.0,
            backoff_cap_s=15.0,
            requested_attempts=3,
            policy_revision="w04",
        )
        self.assertEqual(snapshot.admitted_attempts, expected.admitted_attempts)
        self.assertEqual(
            snapshot.effective_first_event_s,
            expected.effective_first_event_s,
        )
        self.assertEqual(snapshot.policy_revision, "w04")
        self.assert_protected_fields(snapshot, inputs)

    def test_snapshot_is_frozen_and_independent_of_environment(self) -> None:
        environ = {"BRIDGE_FIRST_PROGRESS_HEADER_ENABLED": "true"}
        inputs = DeadlineInputs(
            config_first_event_s=840.0,
            config_idle_s=600.0,
            config_safety_cap_s=1800.0,
        )
        snapshot = bind_first_progress_snapshot(
            inputs,
            header_override_s=240.0,
            enabled=is_header_feature_enabled(environ),
            total_budget_s=900.0,
        )
        original_first_event = snapshot.effective_first_event_s
        environ["BRIDGE_FIRST_PROGRESS_HEADER_ENABLED"] = "false"
        self.assertFalse(is_header_feature_enabled(environ))
        self.assertTrue(snapshot.enabled)
        self.assertEqual(snapshot.header_override_s, 240.0)
        self.assertEqual(
            snapshot.effective_first_event_s,
            original_first_event,
        )
        with self.assertRaises(FrozenInstanceError):
            setattr(snapshot, "effective_first_event_s", 1.0)
        self.assert_protected_fields(snapshot, inputs)

    def test_feature_flag_defaults_to_false(self) -> None:
        self.assertFalse(is_header_feature_enabled({}))

    def test_feature_flag_parses_explicit_values(self) -> None:
        for value in ("1", "true", "TRUE", "yes", "on", " true "):
            with self.subTest(value=value):
                self.assertTrue(
                    is_header_feature_enabled(
                        {"BRIDGE_FIRST_PROGRESS_HEADER_ENABLED": value}
                    )
                )
        for value in ("0", "false", "no", "off", "", "invalid"):
            with self.subTest(value=value):
                self.assertFalse(
                    is_header_feature_enabled(
                        {"BRIDGE_FIRST_PROGRESS_HEADER_ENABLED": value}
                    )
                )

    def test_feature_flag_reads_process_environment(self) -> None:
        with patch.dict(
            os.environ,
            {"BRIDGE_FIRST_PROGRESS_HEADER_ENABLED": "true"},
        ):
            self.assertTrue(is_header_feature_enabled())
            self.assertFalse(is_header_feature_enabled({}))
